#!/usr/bin/env python3
"""
Build projections_feed.json (schema 2) and stat_api_cbb.json for CBB DFS.

Projection priority (per row of drafttable.csv, joined by Draftable ID):
  1. CHEAT SHEET (gid=585863704) - Eric's Projected FP / Combined FP + prop stat lines,
     joined 1-for-1 by Draftable ID. Showdown CPT rows carry the base 1x projection.
  2. FINAL PROJECTIONS (gid=807849522) - DraftKings / FanDuel points + MIN Avg.
  3. PLAYER PROPS (gid=0) - de-vigged Over/Under lines, only games within the slate window.
  4. PROJECTIONS (gid=286321000) - stat averages blend.
  5. Rolling game logs (cbb_game_log.csv) - L5 / L10 / season fantasy points per game.
  6. Salary + game-odds model.

Minutes priority:
  FINAL PROJECTIONS MIN Avg -> PROJECTIONS MIN Avg -> rolling game-log minutes
  (0.5*L5 + 0.3*L10 + 0.2*season) -> salary model.

Team codes are matched through cbb_common.TeamResolver (DK codes -> ESPN codes), and
player names through suffix/accent-free keys with team checks, tight keys and
first-initial + last-name keys for spelling variants.

STAT-API does not cover college basketball, so no STAT-API calls are made. The output
schema is unchanged so index.html stays compatible.
"""

import csv
import io
import json
import math
import os
import re
import statistics
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from cbb_common import (
    TeamResolver, base_key, tight_key, loose_key, num, norm_key, dk_date_iso, opp_from_game,
)

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    EAST = timezone(timedelta(hours=-5))

FEED_OUT = "projections_feed.json"
LEGACY_OUT = "stat_api_cbb.json"
LOG_FILE = "cbb_game_log.csv"

SHEET_BASE = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSlih5zVh4Cc8lD9adZlavkQ3cGIRubL0likj4LYyhuTtdpnnZ-BodsJVBCiQa2HC8kkSNYfGaywd6P/"
    "pub?gid=%s&single=true&output=csv"
)
SHEET_CHEAT_URL = SHEET_BASE % "585863704"
SHEET_FINAL_URL = SHEET_BASE % "807849522"
SHEET_PROPS_URL = SHEET_BASE % "0"
SHEET_PROJECTIONS_URL = SHEET_BASE % "286321000"

OWN_FIELDS = [
    "ownership_gpp_dk", "ownership_cash_dk", "ownership_gpp_fd", "ownership_cash_fd",
    "ownership_cpt_gpp_dk", "ownership_flex_gpp_dk", "ownership_cpt_cash_dk", "ownership_flex_cash_dk",
    "ownership_cpt_gpp_fd", "ownership_flex_gpp_fd", "ownership_cpt_cash_fd", "ownership_flex_cash_fd",
]


def dk_cbb_fp(pts, reb, ast, stl, blk, tov, fg3m):
    """DraftKings CBB: PTS 1, 3PM 0.5, REB 1.25, AST 1.5, STL 2, BLK 2, TO -0.5, DD/TD bonus est."""
    base = pts + fg3m * 0.5 + reb * 1.25 + ast * 1.5 + stl * 2.0 + blk * 2.0 - tov * 0.5
    cats = sum(1 for x in (pts, reb, ast, stl, blk) if x >= 9.0)
    dd = 1.5 * 0.45 if cats >= 2 else (1.5 * 0.15 if pts >= 14 and (reb >= 7.5 or ast >= 7.5) else 0.0)
    return round(max(0.0, base + dd), 2)


def fd_cbb_fp(pts, reb, ast, stl, blk, tov):
    """FanDuel CBB: PTS 1, REB 1.2, AST 1.5, STL 3, BLK 3, TO -1."""
    return round(max(0.0, pts + reb * 1.2 + ast * 1.5 + stl * 3.0 + blk * 3.0 - tov), 2)


def implied_prob(price):
    p = num(price, 0.0)
    if p == 0:
        return 0.5
    return (-p) / (-p + 100.0) if p < 0 else 100.0 / (p + 100.0)


def expected_from_ou(point, over_price, under_price):
    line = num(point, 0.0)
    if line <= 0:
        return 0.0
    if over_price and under_price:
        po, pu = implied_prob(over_price), implied_prob(under_price)
        fair = po / (po + pu) if (po + pu) > 0 else 0.5
    elif over_price:
        fair = min(0.65, max(0.35, implied_prob(over_price) - 0.02))
    else:
        fair = 0.5
    return round(max(0.0, line + (fair - 0.5) * max(0.8, line * 0.22)), 2)


def download_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def read_sheet(url, label, header_probe=None):
    try:
        text = download_text(url)
    except Exception as e:
        print("%s sheet fetch failed: %s" % (label, e))
        return []
    lines = text.splitlines()
    if header_probe:
        idx = next((i for i, l in enumerate(lines[:15]) if header_probe(l)), 0)
        lines = lines[idx:]
    return list(csv.DictReader(io.StringIO("\n".join(lines))))


# ---------------------------------------------------------------- name index

class NameIndex:
    """Index sheet rows by player name with team awareness (teams as ESPN codes)."""

    def __init__(self):
        self.by_base = defaultdict(list)
        self.by_tight = defaultdict(list)
        self.by_loose = defaultdict(list)

    def add(self, name, team, rec):
        item = (team or "", rec)
        self.by_base[base_key(name)].append(item)
        self.by_tight[tight_key(name)].append(item)
        lk = loose_key(name)
        if lk:
            self.by_loose[lk].append(item)

    @staticmethod
    def _pick(items, team):
        if not items:
            return None, ""
        if team:
            same = [r for t, r in items if t == team]
            if same:
                return same[0], "name+team"
            unknown = [r for t, r in items if not t]
            teams = {t for t, _ in items if t}
            if unknown and not teams:
                return unknown[0], "name"
            return None, ""
        if len({id(r) for _, r in items}) == 1:
            return items[0][1], "name"
        return None, ""

    def find(self, name, team):
        rec, how = self._pick(self.by_base.get(base_key(name), []), team)
        if rec is not None:
            return rec, how
        rec, how = self._pick(self.by_tight.get(tight_key(name), []), team)
        if rec is not None:
            return rec, "tight/" + how
        if team:
            items = self.by_loose.get(loose_key(name), [])
            same = [r for t, r in items if t == team]
            # Only accept the initial+last-name match if it is unique on that team.
            if len({id(r) for r in same}) == 1:
                return same[0], "initial+team"
        return None, ""


# ---------------------------------------------------------------- sheets

def load_cheat():
    rows = read_sheet(SHEET_CHEAT_URL, "CHEAT SHEET")
    out = {}
    for r in rows:
        did = str(r.get("Draftable ID") or "").strip()
        if did:
            out[did] = r
    print("CHEAT SHEET: %d rows (%d with Projected FP > 0)" % (
        len(out), sum(1 for r in out.values() if num(r.get("Projected FP")) > 0)))
    return out


def load_final(tr):
    rows = read_sheet(SHEET_FINAL_URL, "FINAL PROJECTIONS")
    idx = NameIndex()
    n = 0
    for r in rows:
        name = (r.get("Player") or "").strip()
        if not name:
            continue
        team = tr.school_to_espn(r.get("Team"))
        opp = tr.school_to_espn(r.get("Opp"))
        pts, reb, ast = num(r.get("PTS Avg")), num(r.get("REB Avg")), num(r.get("AST Avg"))
        stl, blk, tov = num(r.get("STL Avg")), num(r.get("BLK Avg")), num(r.get("TO Avg"))
        dk = num(r.get("DraftKings"))
        fd = num(r.get("FanDuel"))
        if dk <= 0 and pts > 0:
            dk = dk_cbb_fp(pts, reb, ast, stl, blk, tov, 0.0)
        if fd <= 0 and pts > 0:
            fd = fd_cbb_fp(pts, reb, ast, stl, blk, tov)
        idx.add(name, team, {
            "name": name, "team": team, "opp": opp, "minutes": num(r.get("MIN Avg")),
            "dk": round(dk, 2), "fd": round(fd, 2),
            "pts": pts, "reb": reb, "ast": ast, "stl": stl, "blk": blk, "tov": tov,
            "spread": r.get("Spread"), "ou": r.get("O/U"),
        })
        n += 1
    print("FINAL PROJECTIONS: %d players" % n)
    return idx


def load_proj(tr):
    rows = read_sheet(SHEET_PROJECTIONS_URL, "PROJECTIONS")
    idx = NameIndex()
    n = 0
    for r in rows:
        name = (r.get("Player") or "").strip()
        if not name:
            continue
        team = tr.school_to_espn(r.get("Team"))
        pts, reb, ast = num(r.get("PTS Avg")), num(r.get("REB Avg")), num(r.get("AST Avg"))
        stl, blk, tov = num(r.get("STL Avg")), num(r.get("BLK Avg")), num(r.get("TO Avg"))
        fg3 = num(r.get("3PM Avg"))
        idx.add(name, team, {
            "name": name, "team": team, "opp": tr.school_to_espn(r.get("Opp")),
            "minutes": num(r.get("MIN Avg")),
            "dk": dk_cbb_fp(pts, reb, ast, stl, blk, tov, fg3) if pts or reb or ast else 0.0,
            "fd": fd_cbb_fp(pts, reb, ast, stl, blk, tov) if pts or reb or ast else 0.0,
            "pts": pts, "reb": reb, "ast": ast, "stl": stl, "blk": blk, "tov": tov, "fg3m": fg3,
        })
        n += 1
    print("PROJECTIONS: %d players" % n)
    return idx


def load_props(tr, slate_dates):
    rows = read_sheet(SHEET_PROPS_URL, "PLAYER PROPS",
                      header_probe=lambda l: "market" in l.lower() and "description" in l.lower())
    if not rows:
        return NameIndex(), 0
    dates = set()
    for d in slate_dates:
        try:
            dd = datetime.fromisoformat(d).date()
            dates.update([(dd - timedelta(days=1)).isoformat(), dd.isoformat(), (dd + timedelta(days=1)).isoformat()])
        except Exception:
            pass
    paired = {}
    kept = 0
    all_dates = defaultdict(int)
    for r in rows:
        ct = str(r.get("commence_time") or "")
        all_dates[ct[:10]] += 1
        try:
            local = datetime.fromisoformat(ct.replace("Z", "+00:00")).astimezone(EAST).date().isoformat()
        except Exception:
            local = ct[:10]
        if dates and local not in dates:
            continue
        name = (r.get("description") or "").strip()
        market = (r.get("market") or "").strip().lower().replace("_alternate", "")
        label = (r.get("label") or "").strip().lower()
        pt = num(r.get("point"))
        if not name or not market or pt <= 0 or label not in ("over", "under"):
            continue
        kept += 1
        team = ""
        k = (base_key(name), market, (r.get("bookmaker") or "").lower(), pt)
        e = paired.setdefault(k, {"name": name, "point": pt, "over": None, "under": None,
                                  "home": r.get("home_team"), "away": r.get("away_team")})
        e[label] = num(r.get("price"))
    per = defaultdict(lambda: defaultdict(list))
    meta = {}
    for (bk, market, _b, _p), e in paired.items():
        per[bk][market].append(expected_from_ou(e["point"], e["over"], e["under"]))
        meta[bk] = e
    idx = NameIndex()
    for bk, mk in per.items():
        agg = {m: statistics.median(v) for m, v in mk.items() if v}
        pts = agg.get("player_points", 0.0)
        reb = agg.get("player_rebounds", 0.0)
        ast = agg.get("player_assists", 0.0)
        pra = agg.get("player_points_rebounds_assists", 0.0)
        if pts <= 0 and pra > 0:
            pts, reb, ast = pra * 0.58, pra * 0.25, pra * 0.17
        if pts <= 0:
            continue
        fg3 = agg.get("player_threes", 0.0) or pts * 0.09
        stl = agg.get("player_steals", 0.0) or pts * 0.07
        blk = agg.get("player_blocks", 0.0) or reb * 0.09
        tov = agg.get("player_turnovers", 0.0) or pts * 0.12
        e = meta[bk]
        rec = {"name": e["name"], "pts": pts, "reb": reb, "ast": ast, "fg3m": fg3, "stl": stl,
               "blk": blk, "tov": tov, "dk": dk_cbb_fp(pts, reb, ast, stl, blk, tov, fg3),
               "fd": fd_cbb_fp(pts, reb, ast, stl, blk, tov),
               "teams": {tr.school_to_espn(e["home"]), tr.school_to_espn(e["away"])}}
        idx.add(e["name"], "", rec)
    if not kept:
        print("PLAYER PROPS: %d rows, none for slate dates %s (sheet dates: %s) - skipped" % (
            len(rows), sorted(slate_dates), dict(sorted(all_dates.items()))))
    else:
        print("PLAYER PROPS: %d rows in slate window -> %d players" % (kept, len(per)))
    return idx, kept


# ---------------------------------------------------------------- game logs

def parse_log_date(s):
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s).strip(), fmt)
        except Exception:
            pass
    return datetime.min


def load_logs():
    by_name = defaultdict(list)
    if not os.path.exists(LOG_FILE):
        print("No %s yet - rolling minutes/stats unavailable." % LOG_FILE)
        return by_name
    with open(LOG_FILE, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if num(r.get("MIN")) <= 0:
                continue
            by_name[base_key(r.get("PLAYER"))].append({
                "team": (r.get("TEAM") or "").upper(),
                "dt": parse_log_date(r.get("GAME DATE")),
                "min": num(r.get("MIN")), "fp": num(r.get("FP")), "pts": num(r.get("PTS")),
                "reb": num(r.get("REB")), "ast": num(r.get("AST")), "stl": num(r.get("STL")),
                "blk": num(r.get("BLK")), "tov": num(r.get("TOV")), "fg3m": num(r.get("3sPM")),
                "pos": (r.get("POS") or "").upper(),
            })
    for k in by_name:
        by_name[k].sort(key=lambda g: g["dt"], reverse=True)
    print("Game logs: %d players" % len(by_name))
    return by_name


def find_logs(by_name, name, team):
    games = by_name.get(base_key(name)) or []
    if not games:
        tk = tight_key(name)
        for k, v in by_name.items():
            if k.replace(" ", "") == tk:
                games = v
                break
    if not games:
        return []
    if team:
        same = [g for g in games if g["team"] == team]
        if same:
            return same
        teams = {g["team"] for g in games}
        if len(teams) > 1:
            return []
    return games


def rolling(games):
    if not games:
        return None
    def avg(gs, k):
        return sum(g[k] for g in gs) / len(gs) if gs else 0.0
    l5, l10 = games[:5], games[:10]
    mins = {"l5": avg(l5, "min"), "l10": avg(l10, "min"), "season": avg(games, "min")}
    fps = {"l5": avg(l5, "fp"), "l10": avg(l10, "fp"), "season": avg(games, "fp")}
    w = {"l5": 0.5, "l10": 0.3, "season": 0.2}
    proj_min = sum(mins[k] * w[k] for k in w)
    proj_fp = sum(fps[k] * w[k] for k in w)
    stats = {k: 0.6 * avg(l5, k) + 0.4 * avg(games, k) for k in ("pts", "reb", "ast", "stl", "blk", "tov", "fg3m")}
    return {
        "gp": len(games), "min_l5": round(mins["l5"], 1), "min_l10": round(mins["l10"], 1),
        "min_season": round(mins["season"], 1), "fp_l5": round(fps["l5"], 2),
        "fp_season": round(fps["season"], 2), "minutes": round(proj_min, 1),
        "fp": round(proj_fp, 2), "stats": stats, "pos": games[0]["pos"],
    }


# ---------------------------------------------------------------- odds

def _east_date(s):
    try:
        utc = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return utc.astimezone(EAST).date().isoformat()
    except Exception:
        return ""


def load_odds():
    """(espn team, eastern date) -> odds, so later games don't overwrite slate games."""
    out = {}
    if not os.path.exists("cbb_odds.csv"):
        return out
    with open("cbb_odds.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            ds = _east_date(r.get("commence_time"))
            for side, other in (("home", "away"), ("away", "home")):
                ab = (r.get(side + "_abbr") or "").upper()
                if not ab:
                    continue
                rec = {
                    "spread": num(r.get("spread_" + side), None) if r.get("spread_" + side) not in ("", None) else None,
                    "total": num(r.get("total"), None) if r.get("total") not in ("", None) else None,
                    "implied": num(r.get("implied_" + side), None) if r.get("implied_" + side) not in ("", None) else None,
                    "opp": (r.get(other + "_abbr") or "").upper(),
                }
                key = (ab, ds)
                prev = out.get(key)
                if prev is None or (prev["total"] is None and rec["total"] is not None):
                    out[key] = rec
    return out


# ---------------------------------------------------------------- main

def main():
    now = datetime.now(timezone.utc)
    today = now.astimezone(EAST).date()
    if not os.path.exists("drafttable.csv"):
        print("drafttable.csv missing - nothing to project.")
        return 1
    dt = list(csv.DictReader(open("drafttable.csv", encoding="utf-8")))

    tr = TeamResolver()
    tr.learn_from_drafttable(dt)
    team_map = tr.save()
    changed = {k: v for k, v in team_map["dk_to_espn"].items() if k != v}
    print("DK -> ESPN team map:", changed)

    cheat = load_cheat()
    final = load_final(tr)
    proj_sheet = load_proj(tr)
    logs = load_logs()
    odds = load_odds()

    slate_dates = sorted({dk_date_iso(r.get("Game Start Time")) for r in dt if dk_date_iso(r.get("Game Start Time"))})
    props, prop_rows = load_props(tr, set(slate_dates or [today.isoformat()]))

    # ---- per Draftable ID record
    per_id = {}
    counts = defaultdict(int)
    for r in dt:
        did = str(r.get("Draftable ID") or "").strip()
        name = (r.get("Player Name") or "").strip()
        if not did or not name:
            continue
        pos = (r.get("Position") or "").upper()
        team_dk = (r.get("Team") or "").upper()
        ds = dk_date_iso(r.get("Game Start Time"))
        team = tr.dk_to_espn(team_dk, ds)
        opp_dk = opp_from_game(team_dk, r.get("Game")) or ""
        opp = tr.dk_to_espn(opp_dk, ds)
        salary = int(num(r.get("Salary")))
        is_cpt = pos == "CPT"
        slate_type = r.get("Slate Type") or "Classic"
        gt = "showdown" if slate_type.startswith("Showdown") else "classic"

        c = cheat.get(did) or {}
        f, f_how = final.find(name, team)
        s, s_how = proj_sheet.find(name, team)
        p, p_how = props.find(name, "")
        if p is not None and team and p.get("teams") and team not in p["teams"] and any(p["teams"]):
            p = None
        lg = rolling(find_logs(logs, name, team))

        cheat_fp = num(c.get("Projected FP"))
        cheat_comb = num(c.get("Combined FP"))
        final_fp = num((f or {}).get("dk"))
        props_fp = num((p or {}).get("dk"))
        sheet_fp = num((s or {}).get("dk"))
        log_fp = num((lg or {}).get("fp"))

        if cheat_fp > 0:
            fp, src = cheat_fp, "cheat_sheet"
            if final_fp > 0:
                fp = cheat_fp * 0.8 + final_fp * 0.2
        elif cheat_comb > 0:
            fp, src = cheat_comb, "cheat_sheet_combined"
        elif final_fp > 0:
            fp, src = final_fp, "final_projections"
        elif props_fp > 0 and sheet_fp > 0:
            fp, src = props_fp * 0.7 + sheet_fp * 0.3, "props+projections"
        elif props_fp > 0:
            fp, src = props_fp, "props"
        elif sheet_fp > 0:
            fp, src = sheet_fp, "projections_sheet"
        elif log_fp > 0 and lg and lg["gp"] >= 2:
            fp, src = log_fp, "game_log"
        else:
            fp, src = 0.0, ""

        # minutes
        f_min = num((f or {}).get("minutes"))
        s_min = num((s or {}).get("minutes"))
        if f_min > 0:
            minutes, msrc = f_min, "final_projections"
        elif s_min > 0:
            minutes, msrc = s_min, "projections_sheet"
        elif lg and lg["minutes"] > 0:
            minutes, msrc = lg["minutes"], "game_log"
        else:
            minutes, msrc = 0.0, ""

        od = odds.get((team, ds)) or {}
        if fp <= 0:
            eff_sal = salary / 1.5 if is_cpt else salary
            if minutes > 0 and lg and lg["minutes"] > 0 and log_fp > 0:
                fp, src = log_fp, "game_log"
            elif minutes > 0:
                fp, src = minutes * 0.62, "minutes_model"
            elif eff_sal > 0:
                implied = od.get("implied") or 72.0
                fp = max(2.0, (eff_sal / 1000.0) * 3.4 * max(0.88, min(1.14, implied / 72.0)))
                src = "salary_model"
        if minutes <= 0 and salary > 0:
            eff_sal = salary / 1.5 if is_cpt else salary
            minutes = min(36.0, max(4.0, 4.0 + (eff_sal - 3000.0) * 0.0046))
            msrc = "salary_model"

        # stat line: cheat sheet props -> final -> props -> projections sheet -> logs
        def pick(key_c, key_o):
            v = num(c.get(key_c))
            if v > 0:
                return v
            for src_rec in (f, p, s):
                if src_rec and num(src_rec.get(key_o)) > 0:
                    return num(src_rec.get(key_o))
            if lg:
                return lg["stats"].get(key_o, 0.0)
            return 0.0

        pts = pick("Points", "pts")
        reb = pick("Rebounds", "reb")
        ast = pick("Assists", "ast")
        fg3 = pick("Threes", "fg3m")
        stl = pick("Steals", "stl")
        blk = pick("Blocks", "blk")
        tov = pick("Turnovers", "tov")

        fd_fp = num((f or {}).get("fd"))
        if fd_fp <= 0 and (pts or reb or ast):
            fd_fp = fd_cbb_fp(pts, reb, ast, stl, blk, tov)
        if fd_fp <= 0:
            fd_fp = fp * 0.97

        vol = 0.32 if minutes >= 26 else (0.40 if minutes >= 18 else 0.50)
        floor = max(0.0, fp * (1.0 - vol))
        ceiling = fp * (1.0 + vol * 1.25)

        counts[src] += 1
        counts["min:" + (msrc or "none")] += 1
        per_id[did] = {
            "draftable_id": did, "name": name, "pos": pos, "team_dk": team_dk, "team": team,
            "opp_dk": opp_dk, "opp": opp, "salary": salary, "is_cpt": is_cpt, "gt": gt,
            "slate_type": slate_type, "slate": r.get("Role") or "", "date": ds,
            "fp": round(fp, 2), "fd_fp": round(fd_fp, 2), "source": src,
            "minutes": round(minutes, 1), "minutes_source": msrc,
            "floor": round(floor, 2), "ceiling": round(ceiling, 2),
            "pts": round(pts, 2), "reb": round(reb, 2), "ast": round(ast, 2), "fg3m": round(fg3, 2),
            "stl": round(stl, 2), "blk": round(blk, 2), "tov": round(tov, 2),
            "log": lg, "final_match": f_how, "sheet_match": s_how, "status": (r.get("Status") or "").strip(),
            "cheat_implied": num(c.get("Implied FP")),
        }

    # ---- ownership model per slate (classic sums to 800%, showdown flex to ~500%)
    by_slate = defaultdict(list)
    for rec in per_id.values():
        by_slate[rec["slate"]].append(rec)
    for slate, recs in by_slate.items():
        for seat in ("classic", "cpt", "flex"):
            group = [x for x in recs if (seat == "classic" and x["gt"] == "classic")
                     or (seat == "cpt" and x["gt"] == "showdown" and x["is_cpt"])
                     or (seat == "flex" and x["gt"] == "showdown" and not x["is_cpt"])]
            if not group:
                continue
            target = {"classic": 800.0, "cpt": 100.0, "flex": 500.0}[seat]
            scores = []
            for x in group:
                sal = x["salary"] / 1.5 if x["is_cpt"] else x["salary"]
                fpv = x["fp"]
                if sal <= 0 or fpv <= 0:
                    scores.append((x, 0.0))
                    continue
                val = fpv / (sal / 1000.0)
                scores.append((x, math.exp(max(-4.0, min(6.0, (val - 3.4) * 0.8 + (fpv - 18.0) * 0.05)))))
            tot = sum(v for _, v in scores) or 1.0
            for x, v in scores:
                g = round(min(70.0, (v / tot) * target), 2) if v > 0 else 0.0
                csh = round(min(85.0, g * (1.25 if g >= 15 else 0.8)), 2)
                x.setdefault("own", {})[seat] = (g, csh)

    # ---- build feed keyed by date|base name (keep the classic row when a player is on several)
    players = {}
    for did, x in per_id.items():
        bk = base_key(x["name"])
        key = "%s|%s" % (x["date"] or today.isoformat(), bk)
        rec = players.get(key)
        prefer = rec is None or (rec.get("_gt") == "showdown" and x["gt"] == "classic") or (
            rec is not None and rec.get("_cpt") and not x["is_cpt"] and rec.get("_gt") == x["gt"])
        if prefer:
            lg = x["log"] or {}
            own = x.get("own") or {}
            rec = {
                "name": x["name"], "key": norm_key(x["name"]), "base": bk,
                "team": x["team_dk"], "team_espn": x["team"], "position": x["pos"] if not x["is_cpt"] else (lg.get("pos") or ""),
                "opponent": x["opp_dk"], "slate_date": x["date"] or today.isoformat(),
                "minutes": x["minutes"],
                "minutes_p10": round(max(0.0, x["minutes"] - 6.0), 1),
                "minutes_p90": round(min(40.0, x["minutes"] + 5.0), 1),
                "minutes_l5": lg.get("min_l5", 0.0), "minutes_l10": lg.get("min_l10", 0.0),
                "minutes_season": lg.get("min_season", 0.0), "games_played": lg.get("gp", 0),
                "play_probability": 1.0,
                "start_probability": 0.8 if x["minutes"] >= 24 else 0.2,
                "fantasy_pts": x["fp"], "floor": x["floor"], "ceiling": x["ceiling"],
                "fd_fantasy_pts": x["fd_fp"],
                "pts": x["pts"], "reb": x["reb"], "ast": x["ast"], "stl": x["stl"], "blk": x["blk"],
                "tov": x["tov"], "fg3m": x["fg3m"], "dd_prob": 0.0, "td_prob": 0.0, "usage_rate": 0.0,
                "status": x["status"], "zero_reason": "", "source": x["source"],
                "minutes_source": x["minutes_source"],
                "dk": {}, "fd": {}, "slates": {},
                "_gt": x["gt"], "_cpt": x["is_cpt"],
            }
            for fld in OWN_FIELDS:
                rec[fld] = 0.0
            players[key] = rec
        own = x.get("own") or {}
        sal_export = did
        if x["gt"] == "classic":
            g, csh = own.get("classic", (0.0, 0.0))
            blk = rec["dk"].setdefault("classic", {})
            blk.update({"salary": x["salary"], "export_id": sal_export, "fantasy_pts": x["fp"],
                        "position": x["pos"], "own_gpp": g, "own_cash": csh})
            rec["ownership_gpp_dk"], rec["ownership_cash_dk"] = g, csh
            fblk = rec["fd"].setdefault("classic", {})
            fblk.update({"own_gpp": g, "own_cash": csh, "fantasy_pts": x["fd_fp"]})
            rec["ownership_gpp_fd"], rec["ownership_cash_fd"] = g, csh
        else:
            blk = rec["dk"].setdefault("showdown", {})
            if x["is_cpt"]:
                g, csh = own.get("cpt", (0.0, 0.0))
                blk.update({"cpt_salary": x["salary"], "cpt_export_id": sal_export,
                            "cpt_fantasy_pts": round(x["fp"] * 1.5, 2),
                            "own_cpt_gpp": g, "own_cpt_cash": csh})
                rec["ownership_cpt_gpp_dk"], rec["ownership_cpt_cash_dk"] = g, csh
            else:
                g, csh = own.get("flex", (0.0, 0.0))
                blk.update({"salary": x["salary"], "export_id": sal_export, "fantasy_pts": x["fp"],
                            "position": x["pos"], "own_flex_gpp": g, "own_flex_cash": csh})
                rec["ownership_flex_gpp_dk"], rec["ownership_flex_cash_dk"] = g, csh
        if x["gt"] == "classic" or not rec.get("draftable_id"):
            rec["draftable_id"] = did

    index = defaultdict(list)
    legacy = {}
    for key, rec in players.items():
        rec.pop("_gt", None)
        rec.pop("_cpt", None)
        index[rec["base"]].append(key)
        legacy[rec["key"]] = rec

    feed = {
        "updated": now.isoformat(), "schema": 2, "sport": "CBB",
        "dates": slate_dates or [today.isoformat()],
        "slates": [], "players": players, "index": dict(index),
        "by_id": {did: {"fp": x["fp"], "minutes": x["minutes"], "source": x["source"],
                        "minutes_source": x["minutes_source"], "fd_fp": x["fd_fp"],
                        "floor": x["floor"], "ceiling": x["ceiling"],
                        "own": {k: list(v) for k, v in (x.get("own") or {}).items()}}
                  for did, x in per_id.items()},
    }
    with open(FEED_OUT, "w", encoding="utf-8") as fh:
        json.dump(feed, fh, separators=(",", ":"))
    with open(LEGACY_OUT, "w", encoding="utf-8") as fh:
        json.dump({"updated": now.isoformat(), "sport": "CBB", "players": legacy}, fh, separators=(",", ":"))

    src = {k: v for k, v in counts.items() if not k.startswith("min:")}
    msrc = {k[4:]: v for k, v in counts.items() if k.startswith("min:")}
    print("Wrote %d players (%d Draftable IDs) to %s and %s" % (len(players), len(per_id), FEED_OUT, LEGACY_OUT))
    print("Projection sources (per Draftable ID):", dict(sorted(src.items())))
    print("Minutes sources (per Draftable ID):", dict(sorted(msrc.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
