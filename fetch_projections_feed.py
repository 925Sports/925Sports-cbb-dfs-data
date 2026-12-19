#!/usr/bin/env python3
"""
Build projections_feed.json (schema 2) and stat_api_cbb.json for CBB DFS.

Priority order (per 925 Sports spec):
  1. STAT-API first — especially projected minutes, floor/ceiling, usage, and ownership.
  2. Published PLAYER PROPS CSV (de-vigged Over/Under props converted to DK/FD CBB FP).
  3. Published PROJECTIONS CSV (Sportsline / Dimers / RotoWire blend) as lower-weight fallback.
  4. Salary-implied fallback + ownership model for any remaining DK slate players.

Works seamlessly both in GitHub Actions (with STAT_API_KEY) and locally (without STAT_API_KEY).
"""

import csv
import io
import json
import math
import os
import re
import statistics
import unicodedata
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo("America/New_York")
except Exception:
    EAST = timezone(timedelta(hours=-5))

API = "https://api.stat-api.com/api/v1/dfs"
FEED_OUT = "projections_feed.json"
LEGACY_OUT = "stat_api_cbb.json"

SHEET_PROJECTIONS_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSlih5zVh4Cc8lD9adZlavkQ3cGIRubL0likj4LYyhuTtdpnnZ-BodsJVBCiQa2HC8kkSNYfGaywd6P/"
    "pub?gid=286321000&single=true&output=csv"
)
SHEET_PROPS_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSlih5zVh4Cc8lD9adZlavkQ3cGIRubL0likj4LYyhuTtdpnnZ-BodsJVBCiQa2HC8kkSNYfGaywd6P/"
    "pub?gid=0&single=true&output=csv"
)

SKIP_SLATE = re.compile(
    r"in.?game|2nd half|second half|1st half|first half|tiers|women|wcbb", re.I
)
SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\b")
CBB_LEAGUE_CANDIDATES = ("CBB", "NCAAB", "NCAAM", "NCAAMB", "COLLEGE_BASKETBALL")

OWN_FIELDS = [
    "ownership_gpp_dk", "ownership_cash_dk", "ownership_gpp_fd", "ownership_cash_fd",
    "ownership_cpt_gpp_dk", "ownership_flex_gpp_dk", "ownership_cpt_cash_dk", "ownership_flex_cash_dk",
    "ownership_cpt_gpp_fd", "ownership_flex_gpp_fd", "ownership_cpt_cash_fd", "ownership_flex_cash_fd",
]


def norm_key(name):
    text = str(name or "").lower()
    text = re.sub(r"[.'\u2019]", "", text).replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def base_key(name):
    text = unicodedata.normalize("NFD", norm_key(name))
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = SUFFIX.sub(" ", text)
    text = re.sub(r"[^a-z ]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def num(val, default=0.0):
    if val is None or val == "":
        return default
    try:
        out = float(str(val).replace(",", "").strip())
    except (TypeError, ValueError):
        return default
    return out if out == out else default


def to_pct(val):
    v = num(val, 0.0)
    if v <= 0:
        return 0.0
    return round(v * 100.0 if v <= 1.0 else v, 2)


def first(*vals):
    for v in vals:
        if v is not None and v != "":
            return v
    return None


def dk_cbb_fp(pts, reb, ast, stl, blk, tov, fg3m):
    """DraftKings CBB scoring: PTS 1, 3PM 0.5, REB 1.25, AST 1.5, STL 2, BLK 2, TO -0.5 + DD/TD est."""
    base = (
        pts * 1.0
        + fg3m * 0.5
        + reb * 1.25
        + ast * 1.5
        + stl * 2.0
        + blk * 2.0
        - tov * 0.5
    )
    # Soft double-double bonus estimate
    cats = sum(1 for x in (pts, reb, ast, stl, blk) if x >= 9.0)
    dd_bonus = 1.5 * 0.45 if cats >= 2 else (1.5 * 0.15 if pts >= 14 and (reb >= 7.5 or ast >= 7.5) else 0.0)
    return round(max(0.0, base + dd_bonus), 2)


def fd_cbb_fp(pts, reb, ast, stl, blk, tov):
    """FanDuel CBB scoring: PTS 1, REB 1.2, AST 1.5, STL 3, BLK 3, TO -1."""
    return round(
        max(0.0, pts * 1.0 + reb * 1.2 + ast * 1.5 + stl * 3.0 + blk * 3.0 - tov * 1.0),
        2,
    )


def implied_prob_from_american(price):
    p = num(price, 0.0)
    if p == 0:
        return 0.5
    if p < 0:
        return (-p) / (-p + 100.0)
    return 100.0 / (p + 100.0)


def expected_from_ou(point, over_price, under_price):
    """De-vig Over/Under odds to nudge expected stat slightly off the posted line."""
    line = num(point, 0.0)
    if line <= 0:
        return 0.0
    if over_price and under_price:
        po = implied_prob_from_american(over_price)
        pu = implied_prob_from_american(under_price)
        tot = po + pu
        fair_over = (po / tot) if tot > 0 else 0.5
    elif over_price:
        fair_over = min(0.65, max(0.35, implied_prob_from_american(over_price) - 0.02))
    else:
        fair_over = 0.5
    # Small linear nudge proportional to line scale
    scale = max(0.8, line * 0.22)
    return round(max(0.0, line + (fair_over - 0.5) * scale), 2)


# ---------------------------------------------------------------- STAT-API client

class StatApiClient:
    def __init__(self, api_key):
        self.api_key = api_key

    def get(self, path):
        url = API + path
        req = urllib.request.Request(
            url,
            headers={
                "X-API-Key": self.api_key,
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
                "User-Agent": "925Sports-cbb-dfs-data/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))


def rows_of(data, *keys):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


def site_of(slate):
    op = slate.get("operator_id")
    if op in (1, "1"):
        return "dk"
    if op in (2, "2"):
        return "fd"
    text = str(slate.get("operator") or slate.get("operator_name") or "").lower()
    if "draft" in text:
        return "dk"
    if "fan" in text:
        return "fd"
    return ""


def type_of(slate):
    gt = str(slate.get("game_type") or slate.get("slate_type") or "").lower()
    if "showdown" in gt or "single" in gt or "captain" in gt or "mvp" in gt:
        return "showdown"
    if "classic" in gt or "main" in gt or gt == "":
        return "classic"
    return ""


def seat_of(row):
    pl = row.get("player") or {}
    pos = str(first(pl.get("roster_position"), row.get("roster_position"), pl.get("position"), row.get("position")) or "").upper()
    if pos in ("CPT", "MVP", "CAPTAIN"):
        return "cpt"
    return "flex"


def contest_ownership(client, slate_id):
    out = defaultdict(dict)
    try:
        data = client.get(f"/slates/{slate_id}/ownership?limit=1000")
    except Exception:
        return out
    for row in rows_of(data, "ownership", "projections", "data"):
        name = first((row.get("player") or {}).get("name"), row.get("player_name"), row.get("name"))
        if not name:
            continue
        bk = base_key(name)
        kind = "cash" if "cash" in str(row.get("contest_type") or "").lower() else "gpp"
        pct = to_pct(first(row.get("ownership_pct"), row.get("projected_ownership"), row.get("ownership")))
        seat = seat_of(row)
        d = out[bk].setdefault(kind, {})
        if seat == "cpt":
            d["cpt"] = max(d.get("cpt", 0.0), pct)
        else:
            d["own"] = max(d.get("own", 0.0), pct)
            d["flex"] = max(d.get("flex", 0.0), pct)
    return out


def pull_stat_api(api_key, dates):
    """Try CBB league codes on STAT-API and return (slates_out, stat_players_by_key)."""
    if not api_key:
        print("STAT_API_KEY not set — skipping STAT-API pull (using Props + Sheet Projections fallback).")
        return [], {}

    client = StatApiClient(api_key)
    working_league = None
    slates_raw = []

    # Probe league codes
    for lg in CBB_LEAGUE_CANDIDATES:
        found = []
        for d in dates:
            try:
                data = client.get(f"/slates?league={lg}&date={d}&limit=100")
                rows = rows_of(data, "slates", "data")
                if rows:
                    found.extend([(d, r) for r in rows])
            except urllib.error.HTTPError as e:
                print(f"STAT-API probe league={lg} date={d}: HTTP {e.code}")
                if e.code in (401, 403):
                    print("STAT-API authentication failed — check STAT_API_KEY.")
                    return [], {}
            except Exception as e:
                print(f"STAT-API probe league={lg} date={d} error: {e}")
        if found:
            working_league = lg
            slates_raw = found
            print(f"STAT-API matched league={lg} with {len(found)} slates across {dates}")
            break

    # If no candidate matched, inspect unfiltered /slates to log available leagues
    if not slates_raw:
        try:
            data = client.get(f"/slates?date={dates[0]}&limit=100")
            all_sl = rows_of(data, "slates", "data")
            leagues = sorted({str(s.get("league") or s.get("sport") or "") for s in all_sl})
            print(f"STAT-API unfiltered /slates({dates[0]}) returned {len(all_sl)} slates; leagues seen: {leagues}")
            for s in all_sl:
                lg_val = str(s.get("league") or s.get("sport") or "").upper()
                if any(tok in lg_val for tok in ("CBB", "NCAA", "COLLEGE", "MCB")):
                    slates_raw.append((dates[0], s))
        except Exception as e:
            print(f"STAT-API unfiltered /slates check failed: {e}")

    slates_out = []
    players = {}

    for d, slate in slates_raw:
        site = site_of(slate)
        gt = type_of(slate)
        name = str(slate.get("name") or "")
        if not site or not gt or SKIP_SLATE.search(name):
            continue
        part = str(slate.get("part_of_game") or "full").lower()
        if part not in ("", "full", "none"):
            continue
        sid = str(slate.get("id") or "")
        if not sid:
            continue
        meta = {
            "id": sid,
            "site": site,
            "game_type": gt,
            "raw_game_type": str(slate.get("game_type") or "").lower(),
            "date": str(slate.get("date") or d),
            "name": name,
            "main": bool(slate.get("main")),
            "start_time": slate.get("start_time") or "",
            "game_count": int(num(slate.get("game_count"), 0)),
            "operator_slate_id": str(first(slate.get("operator_slate_id"), slate.get("external_id")) or ""),
            "status": str(slate.get("status") or ""),
            "league": working_league or str(slate.get("league") or "CBB"),
        }
        print(f"STAT-API Slate {sid} | {site} {gt} | {meta['date']} | {name}")
        try:
            proj_data = client.get(f"/slates/{sid}/projections?limit=600")
        except Exception as e:
            print(f"  projections failed for slate {sid}: {e}")
            continue
        rows = rows_of(proj_data, "projections", "player_stats", "data")
        if not rows:
            continue
        owns = contest_ownership(client, sid)
        slates_out.append(meta)

        for row in rows:
            pl = row.get("player") or {}
            pr = row.get("projection") or row
            pname = str(first(pl.get("name"), row.get("player_name"), row.get("name")) or "").strip()
            if not pname:
                continue
            bk = base_key(pname)
            rec = players.setdefault(bk, {
                "name": pname,
                "key": norm_key(pname),
                "base": bk,
                "team": str(first(pl.get("team"), row.get("team")) or "").upper(),
                "position": str(first(pl.get("position"), row.get("position")) or "").upper(),
                "opponent": str(first(pl.get("opponent"), row.get("opponent")) or "").upper(),
                "slate_date": meta["date"],
                "source": "stat_api",
                "dk": {},
                "fd": {},
                "slates": {},
            })
            # STAT-API minutes & stat projections (highest priority)
            for f_out, f_in in [
                ("minutes", ("minutes", "projected_minutes", "min")),
                ("minutes_p10", ("minutes_p10",)),
                ("minutes_p90", ("minutes_p90",)),
                ("play_probability", ("play_probability",)),
                ("start_probability", ("start_probability",)),
                ("fantasy_pts", ("fantasy_pts", "fpts", "projected_fp")),
                ("floor", ("floor", "fpts_floor")),
                ("ceiling", ("ceiling", "fpts_ceiling")),
                ("pts", ("pts", "points")),
                ("reb", ("reb", "rebounds")),
                ("ast", ("ast", "assists")),
                ("stl", ("stl", "steals")),
                ("blk", ("blk", "blocks")),
                ("tov", ("tov", "turnovers")),
                ("fg3m", ("fg3m", "threes", "tpm")),
                ("dd_prob", ("dd_prob",)),
                ("td_prob", ("td_prob",)),
                ("usage_rate", ("usage_rate",)),
            ]:
                val = first(*(pr.get(k) for k in f_in))
                v = num(val, None)
                if v is not None and (f_out not in rec or rec[f_out] == 0):
                    rec[f_out] = round(v, 3)

            rec["status"] = str(first(pl.get("status"), row.get("status"), rec.get("status")) or "")

            seat = seat_of(row)
            sal = int(num(first(pl.get("salary"), row.get("salary")), 0))
            fp = round(num(first(pr.get("fantasy_pts"), pr.get("fpts")), 0.0), 3)
            exp_id = str(first(pl.get("operator_player_export_id"), row.get("operator_player_export_id"), pl.get("export_id")) or "")
            blk = rec[site].setdefault(gt, {"slate_id": sid})
            if seat == "cpt":
                blk.update({"cpt_salary": sal, "cpt_export_id": exp_id, "cpt_fantasy_pts": fp})
            else:
                blk.update({"salary": sal, "export_id": exp_id, "fantasy_pts": fp, "position": rec["position"]})

            own_row = row.get("ownership") or {}
            slate_pct = to_pct(first(own_row.get("ownership_pct"), own_row.get("projected_ownership"))) if isinstance(own_row, dict) else 0.0
            o_map = owns.get(bk) or {}
            if gt == "classic":
                g = (o_map.get("gpp") or {}).get("own") or slate_pct
                c = (o_map.get("cash") or {}).get("own") or 0.0
                blk.update({"own_gpp": round(g, 2), "own_cash": round(c, 2)})
                rec[f"ownership_gpp_{site}"] = round(g, 2)
                rec[f"ownership_cash_{site}"] = round(c, 2)
            else:
                for kind in ("gpp", "cash"):
                    o = o_map.get(kind) or {}
                    cpt_o = o.get("cpt") or (slate_pct if (kind == "gpp" and seat == "cpt") else 0.0)
                    flx_o = o.get("flex") or (slate_pct if (kind == "gpp" and seat == "flex") else 0.0)
                    blk[f"own_cpt_{kind}"] = round(cpt_o, 2)
                    blk[f"own_flex_{kind}"] = round(flx_o, 2)
                    rec[f"ownership_cpt_{kind}_{site}"] = round(cpt_o, 2)
                    rec[f"ownership_flex_{kind}_{site}"] = round(flx_o, 2)

            rec["slates"][sid] = dict(blk)

    print(f"STAT-API returned {len(players)} unique CBB players across {len(slates_out)} slates")
    return slates_out, players


# ---------------------------------------------------------------- Google Sheets CSVs

def download_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read().decode("utf-8", errors="replace")


def pull_sheet_props():
    """Parse published PLAYER PROPS CSV (gid=0) into per-player expected stat projections."""
    by_player = defaultdict(lambda: defaultdict(list))
    try:
        text = download_text(SHEET_PROPS_URL)
    except Exception as e:
        print(f"PLAYER PROPS sheet fetch failed: {e}")
        return {}

    lines = [l for l in text.splitlines() if l.strip()]
    header_idx = next((i for i, l in enumerate(lines[:15]) if "market" in l.lower() and "description" in l.lower()), -1)
    if header_idx < 0:
        print("PLAYER PROPS CSV header not found.")
        return {}

    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    # Group by (player_bk, market, bookmaker) so Over & Under pair cleanly
    paired = defaultdict(lambda: {"point": 0.0, "over": None, "under": None, "name": ""})
    row_count = 0
    for row in reader:
        name = (row.get("description") or "").strip()
        market = (row.get("market") or "").strip().lower()
        book = (row.get("bookmaker") or "book").strip().lower()
        label = (row.get("label") or "").strip().lower()
        pt = num(row.get("point"), 0.0)
        price = num(row.get("price"), 0.0)
        if not name or not market or pt <= 0:
            continue
        row_count += 1
        bk = base_key(name)
        entry = paired[(bk, market, book)]
        entry["name"] = name
        entry["point"] = pt
        if label == "over":
            entry["over"] = price
        elif label == "under":
            entry["under"] = price

    names = {}
    for (bk, market, _book), entry in paired.items():
        names[bk] = entry["name"]
        exp_val = expected_from_ou(entry["point"], entry["over"], entry["under"])
        by_player[bk][market].append(exp_val)

    out = {}
    for bk, mkts in by_player.items():
        agg = {m: round(statistics.median(vals), 2) for m, vals in mkts.items() if vals}
        pts = agg.get("player_points", 0.0)
        reb = agg.get("player_rebounds", 0.0)
        ast = agg.get("player_assists", 0.0)
        fg3m = agg.get("player_threes", 0.0)
        stl = agg.get("player_steals", 0.0)
        blk = agg.get("player_blocks", 0.0)
        tov = agg.get("player_turnovers", 0.0)
        pra = agg.get("player_points_rebounds_assists", 0.0)
        pr = agg.get("player_points_rebounds", 0.0)
        pa = agg.get("player_points_assists", 0.0)
        ra = agg.get("player_rebounds_assists", 0.0)
        bs = agg.get("player_blocks_steals", 0.0)

        # Backfill missing single stats from combo props where possible
        if pra > 0 and pts > 0 and reb > 0 and ast == 0:
            ast = round(max(0.0, pra - pts - reb), 2)
        elif pra > 0 and pts > 0 and ast > 0 and reb == 0:
            reb = round(max(0.0, pra - pts - ast), 2)
        elif pr > 0 and pts > 0 and reb == 0:
            reb = round(max(0.0, pr - pts), 2)
        elif pa > 0 and pts > 0 and ast == 0:
            ast = round(max(0.0, pa - pts), 2)
        if bs > 0 and stl == 0 and blk == 0:
            stl = round(bs * 0.55, 2)
            blk = round(bs * 0.45, 2)

        # Only compute prop FP if we have at least PTS or PRA
        prop_dk = 0.0
        prop_fd = 0.0
        if pts > 0 or pra > 0:
            if pts == 0 and pra > 0:
                pts, reb, ast = round(pra * 0.58, 2), round(pra * 0.25, 2), round(pra * 0.17, 2)
            # Small baseline for unpropped peripheral stats
            stl_e = stl if stl > 0 else round(0.85 * (pts / 12.0), 2)
            blk_e = blk if blk > 0 else round(0.45 * (reb / 5.0), 2)
            tov_e = tov if tov > 0 else round(1.5 * (pts / 12.0), 2)
            fg3_e = fg3m if fg3m > 0 else round(1.1 * (pts / 12.0), 2)
            prop_dk = dk_cbb_fp(pts, reb, ast, stl_e, blk_e, tov_e, fg3_e)
            prop_fd = fd_cbb_fp(pts, reb, ast, stl_e, blk_e, tov_e)

        out[bk] = {
            "name": names.get(bk, ""),
            "pts": pts, "reb": reb, "ast": ast, "fg3m": fg3m,
            "stl": stl, "blk": blk, "tov": tov,
            "pra": pra, "pr": pr, "pa": pa, "ra": ra, "bs": bs,
            "prop_dk_fp": prop_dk,
            "prop_fd_fp": prop_fd,
            "markets_count": len(agg),
        }

    print(f"PLAYER PROPS sheet: parsed {row_count} prop rows -> {len(out)} unique players")
    return out


def pull_sheet_projections():
    """Parse published PROJECTIONS CSV (gid=286321000, Dimers/RotoWire/Sportsline blend)."""
    out = {}
    try:
        text = download_text(SHEET_PROJECTIONS_URL)
    except Exception as e:
        print(f"PROJECTIONS sheet fetch failed: {e}")
        return {}

    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        name = (row.get("Player") or "").strip()
        if not name:
            continue
        bk = base_key(name)
        pts = num(row.get("PTS Avg"), 0.0)
        reb = num(row.get("REB Avg"), 0.0)
        ast = num(row.get("AST Avg"), 0.0)
        fg3m = num(row.get("3PM Avg"), 0.0)
        stl = num(row.get("STL Avg"), 0.0)
        blk = num(row.get("BLK Avg"), 0.0)
        tov = num(row.get("TO Avg"), 0.0)
        mins = num(row.get("MIN Avg"), 0.0)
        fpts_raw = num(row.get("FPTS Avg"), 0.0)
        calc_dk = dk_cbb_fp(pts, reb, ast, stl, blk, tov, fg3m)
        calc_fd = fd_cbb_fp(pts, reb, ast, stl, blk, tov)
        dk_fp = fpts_raw if fpts_raw > 0 else calc_dk
        out[bk] = {
            "name": name,
            "position": (row.get("Position") or "").strip().upper(),
            "team": (row.get("Team") or "").strip().upper(),
            "opp": (row.get("Opp") or "").strip().upper(),
            "minutes": round(mins, 2),
            "pts": round(pts, 2),
            "reb": round(reb, 2),
            "ast": round(ast, 2),
            "fg3m": round(fg3m, 2),
            "stl": round(stl, 2),
            "blk": round(blk, 2),
            "tov": round(tov, 2),
            "dk_fp": round(dk_fp, 2),
            "fd_fp": round(calc_fd, 2),
        }

    print(f"PROJECTIONS sheet: parsed {len(out)} players")
    return out


# ---------------------------------------------------------------- Ownership model + merge

def load_dk_slate_players():
    """Load current DK slate rows from players.csv so we can guarantee coverage & ownership."""
    if not os.path.exists("players.csv"):
        return []
    with open("players.csv", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_odds_by_abbr():
    if not os.path.exists("cbb_odds.csv"):
        return {}
    out = {}
    with open("cbb_odds.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ha = (row.get("home_abbr") or "").upper()
            aa = (row.get("away_abbr") or "").upper()
            if ha:
                out[ha] = {
                    "implied": num(row.get("implied_home"), 72.0),
                    "total": num(row.get("total"), 144.0),
                    "spread": num(row.get("spread_home"), 0.0),
                }
            if aa:
                out[aa] = {
                    "implied": num(row.get("implied_away"), 72.0),
                    "total": num(row.get("total"), 144.0),
                    "spread": num(row.get("spread_away"), 0.0),
                }
    return out


def model_slate_ownership(slate_rows, merged_players):
    """Compute realistic GPP/Cash ownership per slate when STAT-API ownership is absent."""
    by_slate = defaultdict(list)
    for r in slate_rows:
        by_slate[(r.get("Slate") or "", r.get("Slate Type") or "Classic")].append(r)

    own_map = defaultdict(dict)  # bk -> {gpp, cash, cpt_gpp, flex_gpp}
    for (slate_name, slate_type), rows in by_slate.items():
        is_sd = slate_type.startswith("Showdown")
        target_sum = 600.0 if is_sd else 800.0
        scored = []
        for r in rows:
            bk = base_key(r.get("Player Name") or "")
            sal = num(r.get("Salary"), 0.0)
            pos = (r.get("Position") or "").upper()
            rec = merged_players.get(bk) or {}
            fp = num(rec.get("fantasy_pts"), 0.0)
            if is_sd and pos == "CPT":
                fp_eff = fp * 1.5
            else:
                fp_eff = fp
            if sal <= 0 or fp_eff <= 0:
                continue
            val = (fp_eff / (sal / 1000.0))
            # Combine value + raw projection for chalk curve
            raw_score = math.exp(max(-4.0, min(6.0, (val - 3.2) * 0.85 + (fp_eff - 18.0) * 0.045)))
            scored.append((bk, pos, raw_score))

        tot = sum(s for _, _, s in scored) or 1.0
        for bk, pos, sc in scored:
            gpp = round(min(65.0, max(0.5, (sc / tot) * target_sum)), 2)
            cash = round(min(80.0, gpp * (1.28 if gpp >= 15 else 0.78)), 2)
            if is_sd:
                if pos == "CPT":
                    own_map[bk]["cpt_gpp"] = max(own_map[bk].get("cpt_gpp", 0.0), round(gpp * 0.35, 2))
                    own_map[bk]["cpt_cash"] = max(own_map[bk].get("cpt_cash", 0.0), round(cash * 0.35, 2))
                else:
                    own_map[bk]["flex_gpp"] = max(own_map[bk].get("flex_gpp", 0.0), gpp)
                    own_map[bk]["flex_cash"] = max(own_map[bk].get("flex_cash", 0.0), cash)
            else:
                own_map[bk]["gpp"] = max(own_map[bk].get("gpp", 0.0), gpp)
                own_map[bk]["cash"] = max(own_map[bk].get("cash", 0.0), cash)
    return own_map


def main():
    now = datetime.now(timezone.utc)
    today = now.astimezone(EAST).date()
    dates = [today.isoformat(), (today + timedelta(days=1)).isoformat()]
    api_key = os.environ.get("STAT_API_KEY", "").strip()

    slates_out, stat_players = pull_stat_api(api_key, dates)
    props_map = pull_sheet_props()
    sheet_proj = pull_sheet_projections()
    dk_rows = load_dk_slate_players()
    odds_map = load_odds_by_abbr()

    # Collect all known player keys
    all_bks = set(stat_players.keys()) | set(props_map.keys()) | set(sheet_proj.keys())
    dk_meta = {}
    for r in dk_rows:
        pname = (r.get("Player Name") or "").strip()
        if not pname:
            continue
        bk = base_key(pname)
        all_bks.add(bk)
        sal = int(num(r.get("Salary"), 0))
        pos = (r.get("Position") or "").upper()
        if bk not in dk_meta or (dk_meta[bk]["pos"] == "CPT" and pos != "CPT"):
            dk_meta[bk] = {
                "name": pname,
                "pos": pos,
                "team": (r.get("Team") or "").upper(),
                "opp": (r.get("Opponent") or "").upper(),
                "salary": sal,
                "draftable_id": str(r.get("Draftable ID") or ""),
                "slate_type": r.get("Slate Type") or "Classic",
            }

    merged = {}
    for bk in sorted(all_bks):
        sa = stat_players.get(bk) or {}
        pr = props_map.get(bk) or {}
        sp = sheet_proj.get(bk) or {}
        dk = dk_meta.get(bk) or {}

        name = first(sa.get("name"), dk.get("name"), pr.get("name"), sp.get("name")) or bk
        team = first(sa.get("team"), dk.get("team"), sp.get("team")) or ""
        opp = first(sa.get("opponent"), dk.get("opp"), sp.get("opp")) or ""
        pos = first(dk.get("pos"), sa.get("position"), sp.get("position")) or "G"
        sal = int(num(dk.get("salary"), 0))

        # 1. Minutes priority: STAT-API first -> Sheet Projections -> salary-implied estimate
        sa_min = num(sa.get("minutes"), 0.0)
        sp_min = num(sp.get("minutes"), 0.0)
        if sa_min > 0:
            minutes = sa_min
            min_source = "stat_api"
        elif sp_min > 0:
            minutes = sp_min
            min_source = "sheet_proj"
        elif sal > 0:
            # Conservative CBB minutes estimate from DK salary ($3k -> 10m, $9k -> 35m)
            eff_sal = sal / 1.5 if pos == "CPT" else sal
            minutes = round(min(37.0, max(8.0, 8.0 + (eff_sal - 3000.0) * 0.0045)), 1)
            min_source = "salary_model"
        else:
            minutes = 0.0
            min_source = "none"

        # 2. Fantasy points priority: STAT-API first -> Props blend -> Sheet Projections -> Salary/Odds model
        sa_fp = num(sa.get("fantasy_pts"), 0.0)
        prop_fp = num(pr.get("prop_dk_fp"), 0.0)
        sp_fp = num(sp.get("dk_fp"), 0.0)

        if sa_fp > 0 and prop_fp > 0:
            # STAT-API prioritized (70%) + live props (30%)
            fp = round(sa_fp * 0.70 + prop_fp * 0.30, 2)
            proj_source = "stat_api+props"
        elif sa_fp > 0:
            fp = round(sa_fp, 2)
            proj_source = "stat_api"
        elif prop_fp > 0 and sp_fp > 0:
            # Props prioritized (70%) + Sheet fallback (30%)
            fp = round(prop_fp * 0.70 + sp_fp * 0.30, 2)
            proj_source = "props+sheet"
        elif prop_fp > 0:
            fp = round(prop_fp, 2)
            proj_source = "props"
        elif sp_fp > 0:
            fp = round(sp_fp, 2)
            proj_source = "sheet_proj"
        elif sal > 0:
            eff_sal = sal / 1.5 if pos == "CPT" else sal
            team_imp = (odds_map.get(team) or {}).get("implied", 72.0)
            pace_mult = max(0.88, min(1.14, team_imp / 72.0))
            fp = round(max(4.0, (eff_sal / 1000.0) * 3.75 * pace_mult), 2)
            proj_source = "salary_model"
        else:
            fp = 0.0
            proj_source = "none"

        # Stat lines: STAT-API -> Props -> Sheet
        pts = round(num(first(sa.get("pts"), pr.get("pts"), sp.get("pts")), 0.0), 2)
        reb = round(num(first(sa.get("reb"), pr.get("reb"), sp.get("reb")), 0.0), 2)
        ast = round(num(first(sa.get("ast"), pr.get("ast"), sp.get("ast")), 0.0), 2)
        stl = round(num(first(sa.get("stl"), pr.get("stl"), sp.get("stl")), 0.0), 2)
        blk = round(num(first(sa.get("blk"), pr.get("blk"), sp.get("blk")), 0.0), 2)
        tov = round(num(first(sa.get("tov"), pr.get("tov"), sp.get("tov")), 0.0), 2)
        fg3m = round(num(first(sa.get("fg3m"), pr.get("fg3m"), sp.get("fg3m")), 0.0), 2)

        # Floor & Ceiling
        sa_floor = num(sa.get("floor"), 0.0)
        sa_ceil = num(sa.get("ceiling"), 0.0)
        vol = 0.34 if minutes >= 26 else (0.42 if minutes >= 18 else 0.52)
        floor = round(sa_floor if sa_floor > 0 else max(0.0, fp * (1.0 - vol)), 2)
        ceiling = round(sa_ceil if sa_ceil > 0 else fp * (1.0 + vol * 1.25), 2)

        rec = {
            "name": name,
            "key": norm_key(name),
            "base": bk,
            "team": team,
            "position": pos,
            "opponent": opp,
            "slate_date": sa.get("slate_date") or dates[0],
            "minutes": round(minutes, 2),
            "minutes_p10": round(num(sa.get("minutes_p10"), max(0.0, minutes - 6.0)), 2) if minutes > 0 else 0.0,
            "minutes_p90": round(num(sa.get("minutes_p90"), min(40.0, minutes + 5.0)), 2) if minutes > 0 else 0.0,
            "play_probability": round(num(sa.get("play_probability"), 1.0), 3),
            "start_probability": round(num(sa.get("start_probability"), 0.8 if minutes >= 24 else 0.2), 3),
            "fantasy_pts": fp,
            "floor": floor,
            "ceiling": ceiling,
            "pts": pts,
            "reb": reb,
            "ast": ast,
            "stl": stl,
            "blk": blk,
            "tov": tov,
            "fg3m": fg3m,
            "dd_prob": round(num(sa.get("dd_prob"), 0.0), 3),
            "td_prob": round(num(sa.get("td_prob"), 0.0), 3),
            "usage_rate": round(num(sa.get("usage_rate"), 0.0), 3),
            "status": sa.get("status") or "",
            "zero_reason": "",
            "source": proj_source,
            "minutes_source": min_source,
            "dk": sa.get("dk") or {},
            "fd": sa.get("fd") or {},
            "slates": sa.get("slates") or {},
        }
        for of in OWN_FIELDS:
            rec[of] = round(num(sa.get(of), 0.0), 2)
        merged[bk] = rec

    # Fill ownership model for players without STAT-API ownership
    own_model = model_slate_ownership(dk_rows, merged)
    for bk, rec in merged.items():
        om = own_model.get(bk) or {}
        if rec["ownership_gpp_dk"] <= 0 and om.get("gpp"):
            rec["ownership_gpp_dk"] = om["gpp"]
            rec["ownership_cash_dk"] = om.get("cash", om["gpp"])
            rec["ownership_gpp_fd"] = om["gpp"]
            rec["ownership_cash_fd"] = om.get("cash", om["gpp"])
        if rec["ownership_cpt_gpp_dk"] <= 0 and om.get("cpt_gpp"):
            rec["ownership_cpt_gpp_dk"] = om["cpt_gpp"]
            rec["ownership_cpt_cash_dk"] = om.get("cpt_cash", om["cpt_gpp"])
        if rec["ownership_flex_gpp_dk"] <= 0 and om.get("flex_gpp"):
            rec["ownership_flex_gpp_dk"] = om["flex_gpp"]
            rec["ownership_flex_cash_dk"] = om.get("flex_cash", om["flex_gpp"])

    # Build schema 2 projections_feed.json
    feed_players = {}
    feed_index = {}
    legacy_players = {}
    for bk, rec in merged.items():
        dk_key = f"{rec['slate_date']}|{bk}"
        feed_players[dk_key] = rec
        feed_index[bk] = [dk_key]
        legacy_players[rec["key"]] = rec

    feed = {
        "updated": now.isoformat(),
        "schema": 2,
        "sport": "CBB",
        "dates": dates,
        "slates": slates_out,
        "players": feed_players,
        "index": feed_index,
    }
    with open(FEED_OUT, "w", encoding="utf-8") as f:
        json.dump(feed, f, separators=(",", ":"))

    legacy = {
        "updated": now.isoformat(),
        "sport": "CBB",
        "players": legacy_players,
    }
    with open(LEGACY_OUT, "w", encoding="utf-8") as f:
        json.dump(legacy, f, separators=(",", ":"))

    by_src = defaultdict(int)
    for rec in merged.values():
        by_src[rec["source"]] += 1
    print(f"Wrote {len(feed_players)} players to {FEED_OUT} and {LEGACY_OUT}. Sources: {dict(by_src)}")


if __name__ == "__main__":
    main()
