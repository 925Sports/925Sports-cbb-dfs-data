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



def load_live_props():
    """Load cbb_props.csv written by fetch_props.py. Returns {(base_key, team): {market: median line}}."""
    path = "cbb_props.csv"
    if not os.path.exists(path):
        print("Live props: cbb_props.csv not found")
        return {}
    grouped = defaultdict(lambda: defaultdict(list))
    teams_by_name = defaultdict(set)
    n = 0
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            name = (r.get("player") or "").strip()
            market = (r.get("market") or "").strip().lower()
            line = num(r.get("line"))
            team = (r.get("team") or "").strip().upper()
            if not name or not market or line <= 0:
                continue
            bk = base_key(name)
            grouped[(bk, team)][market].append(line)
            teams_by_name[bk].add(team)
            n += 1
    out = {}
    for key, mk in grouped.items():
        out[key] = {m: statistics.median(v) for m, v in mk.items() if v}
    print("Live props: %d rows -> %d player-team groups" % (n, len(out)))
    return out


def live_prop_components(markets, lg, sheet_stats):
    """Turn prop lines into a DK-implied stat line. Missing stl/blk/tov/3pm come from game logs."""
    if not markets:
        return None
    pts = num(markets.get("points"))
    reb = num(markets.get("reb"))
    ast = num(markets.get("ast"))
    pra = num(markets.get("pra"))
    pr = num(markets.get("pr"))
    pa = num(markets.get("pa"))
    ra = num(markets.get("ra"))
    log_stats = (lg or {}).get("stats") or {}
    sp = num(log_stats.get("pts")) or num((sheet_stats or {}).get("pts"))
    sr = num(log_stats.get("reb")) or num((sheet_stats or {}).get("reb"))
    sa = num(log_stats.get("ast")) or num((sheet_stats or {}).get("ast"))
    if pts <= 0:
        if pra > 0 and reb > 0 and ast > 0:
            pts = pra - reb - ast
        elif pr > 0 and reb > 0:
            pts = pr - reb
        elif pa > 0 and ast > 0:
            pts = pa - ast
        elif pra > 0:
            tot = sp + sr + sa
            if tot > 0:
                pts, reb, ast = pra * sp / tot, pra * sr / tot, pra * sa / tot
            else:
                pts, reb, ast = pra * 0.58, pra * 0.25, pra * 0.17
    if pts <= 0:
        return None
    if reb <= 0:
        if pr > 0 and pts > 0:
            reb = max(0.0, pr - pts)
        elif ra > 0 and ast > 0:
            reb = max(0.0, ra - ast)
        elif pra > 0 and pts > 0 and ast > 0:
            reb = max(0.0, pra - pts - ast)
        else:
            reb = sr
    if ast <= 0:
        if pa > 0 and pts > 0:
            ast = max(0.0, pa - pts)
        elif ra > 0 and reb > 0:
            ast = max(0.0, ra - reb)
        elif pra > 0 and pts > 0 and reb > 0:
            ast = max(0.0, pra - pts - reb)
        else:
            ast = sa
    fg3 = num(markets.get("3pm")) or num(log_stats.get("fg3m")) or pts * 0.09
    stl = num(markets.get("stl")) or num(log_stats.get("stl")) or pts * 0.07
    blk = num(markets.get("blk")) or num(log_stats.get("blk")) or max(reb, 0.0) * 0.09
    tov = num(markets.get("tov")) or num(log_stats.get("tov")) or pts * 0.12
    return {
        "pts": pts, "reb": reb, "ast": ast, "fg3m": fg3, "stl": stl, "blk": blk, "tov": tov,
        "dk": dk_cbb_fp(pts, reb, ast, stl, blk, tov, fg3),
        "lines": markets,
    }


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


INJURY_FILE = "cbb_injuries.csv"
OUT_STATUSES = {"OUT", "O", "IR", "IL", "SUSP", "SUSPENDED"}


def load_injuries():
    """Load cbb_injuries.csv -> lookup by (team, base_key), (team, tight_key), and base_key."""
    by_team_base = {}
    by_team_tight = {}
    by_base = defaultdict(list)
    if not os.path.exists(INJURY_FILE):
        return by_team_base, by_team_tight, by_base
    with open(INJURY_FILE, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            player = (r.get("player") or "").strip()
            team = (r.get("team") or "").upper()
            status = (r.get("status") or "").strip().upper()
            if not player or not status:
                continue
            rec = {
                "player": player, "team": team, "status": status,
                "injury": (r.get("injury") or "").strip(),
                "note": (r.get("note") or "").strip(),
                "updated": (r.get("updated") or "").strip(),
                "source": (r.get("source") or "").strip(),
            }
            bk, tk = base_key(player), tight_key(player)
            if team:
                by_team_base[(team, bk)] = rec
                by_team_tight[(team, tk)] = rec
            by_base[bk].append(rec)
    print("Injuries loaded: %d rows from %s" % (len(by_team_base), INJURY_FILE))
    return by_team_base, by_team_tight, by_base


def find_injury(inj_idx, name, team, log_team=""):
    by_tb, by_tt, by_b = inj_idx
    bk, tk = base_key(name), tight_key(name)
    for t in (log_team, team):
        if t and (t, bk) in by_tb:
            return by_tb[(t, bk)]
        if t and (t, tk) in by_tt:
            return by_tt[(t, tk)]
    cands = by_b.get(bk) or []
    if len(cands) == 1 and (not team or not cands[0]["team"]):
        return cands[0]
    return None


def load_logs():
    by_name = defaultdict(list)
    team_scores = defaultdict(dict)
    team_dates = defaultdict(set)
    team_roster = defaultdict(lambda: defaultdict(list))
    if not os.path.exists(LOG_FILE):
        print("No %s yet - rolling minutes/stats unavailable." % LOG_FILE)
        return by_name, {}, team_dates, team_roster
    with open(LOG_FILE, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            team = (r.get("TEAM") or "").upper()
            gd = (r.get("GAME DATE") or "").strip()
            dt = parse_log_date(gd)
            sc = (r.get("SCORE") or "").strip()
            if team and gd and "-" in sc and gd not in team_scores[team]:
                try:
                    tpts = float(sc.split("-", 1)[0])
                    if 30.0 <= tpts <= 150.0:
                        team_scores[team][gd] = tpts
                except ValueError:
                    pass
            if num(r.get("MIN")) <= 0:
                continue
            st_raw = (r.get("STARTER") or "").strip()
            starter = int(st_raw) if st_raw in ("0", "1") else None
            bk = base_key(r.get("PLAYER"))
            rec = {
                "team": team, "dt": dt, "gd": gd,
                "min": num(r.get("MIN")), "fp": num(r.get("FP")), "pts": num(r.get("PTS")),
                "reb": num(r.get("REB")), "ast": num(r.get("AST")), "stl": num(r.get("STL")),
                "blk": num(r.get("BLK")), "tov": num(r.get("TOV")), "fg3m": num(r.get("3sPM")),
                "pos": (r.get("POS") or "").upper(), "starter": starter,
            }
            by_name[bk].append(rec)
            if team and dt != datetime.min:
                team_dates[team].add(dt)
                team_roster[team][bk].append(rec)
    for k in by_name:
        by_name[k].sort(key=lambda g: g["dt"], reverse=True)
    for t in team_roster:
        for bk in team_roster[t]:
            team_roster[t][bk].sort(key=lambda g: g["dt"], reverse=True)
    team_ppg = {t: sum(v.values()) / len(v) for t, v in team_scores.items() if len(v) >= 3}
    print("Game logs: %d players | team PPG: %d teams" % (len(by_name), len(team_ppg)))
    return by_name, team_ppg, team_dates, team_roster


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


def _ewma(games, key, decay):
    if not games:
        return 0.0
    ws = [decay ** i for i in range(len(games))]
    return sum(g[key] * w for g, w in zip(games, ws)) / sum(ws)


def rolling(games):
    if not games:
        return None
    def avg(gs, k):
        return sum(g[k] for g in gs) / len(gs) if gs else 0.0
    gp = len(games)
    l3, l5, l10 = games[:3], games[:5], games[:10]
    mins = {"l3": avg(l3, "min"), "l5": avg(l5, "min"), "l10": avg(l10, "min"), "season": avg(games, "min")}
    fps = {"l5": avg(l5, "fp"), "l10": avg(l10, "fp"), "season": avg(games, "fp")}
    # Faster EWMA(0.65) + role-change detection (out-of-sample validated vs EWMA 0.75)
    proj_min = _ewma(games, "min", 0.65)
    if gp >= 5 and abs(mins["l3"] - mins["season"]) >= 6.0:
        proj_min = 0.75 * proj_min + 0.25 * mins["l3"]
    # Starter rate over last 5 games with known ESPN boxscore STARTER flag
    st_vals = [g["starter"] for g in l5 if g.get("starter") in (0, 1)]
    starter_rate_l5 = (sum(st_vals) / len(st_vals)) if len(st_vals) >= 2 else None
    if starter_rate_l5 is not None:
        proj_min = max(2.0, min(40.0, proj_min + 1.5 * (starter_rate_l5 - 0.5)))
    proj_fp = _ewma(games, "fp", 0.85)
    fp_std = (
        math.sqrt(sum((g["fp"] - fps["season"]) ** 2 for g in games) / gp)
        if gp >= 5 else 0.0
    )
    stats = {k: _ewma(games, k, 0.85) for k in ("pts", "reb", "ast", "stl", "blk", "tov", "fg3m")}
    return {
        "gp": gp, "team": games[0]["team"],
        "min_l3": round(mins["l3"], 1), "min_l5": round(mins["l5"], 1), "min_l10": round(mins["l10"], 1),
        "min_season": round(mins["season"], 1), "fp_l5": round(fps["l5"], 2),
        "fp_season": round(fps["season"], 2), "minutes": round(proj_min, 1),
        "fp": round(proj_fp, 2), "fp_std": round(fp_std, 2),
        "starter_rate_l5": round(starter_rate_l5, 2) if starter_rate_l5 is not None else None,
        "stats": stats, "pos": games[0]["pos"],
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
    logs, team_ppg, team_dates, team_roster = load_logs()
    injuries = load_injuries()
    odds = load_odds()

    slate_dates = sorted({dk_date_iso(r.get("Game Start Time")) for r in dt if dk_date_iso(r.get("Game Start Time"))})
    props, prop_rows = load_props(tr, set(slate_dates or [today.isoformat()]))
    live_props = load_live_props()
    live_prop_hits = 0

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
        live_mk = live_props.get((base_key(name), team))
        if live_mk is None:
            # Name-only fallback only when that name has props for exactly one team.
            name_teams = [t for (bk, t) in live_props if bk == base_key(name)]
            if len(set(name_teams)) == 1 and (not team or name_teams[0] in ("", team)):
                live_mk = live_props.get((base_key(name), name_teams[0]))
        live_rec = live_prop_components(live_mk, lg, None)
        live_fp = num((live_rec or {}).get("dk"))
        if live_fp > 0:
            live_prop_hits += 1
            # Live market lines replace the stale published props sheet when both exist.
            p = live_rec

        cheat_fp = num(c.get("Projected FP"))
        cheat_comb = num(c.get("Combined FP"))
        final_fp = num((f or {}).get("dk"))
        props_fp = num((p or {}).get("dk"))
        sheet_fp = num((s or {}).get("dk"))
        gp = (lg or {}).get("gp", 0)
        log_fp_raw = num((lg or {}).get("fp"))
        eff_sal = (salary / 1.5) if is_cpt else float(salary)

        # Resolve game odds (live ESPN odds with CHEAT SHEET fallback)
        od = odds.get((team, ds)) or {}
        spread = od.get("spread")
        ou_total = od.get("total")
        implied_tt = od.get("implied")
        if spread is None and (c.get("Spread") or "").strip():
            spread = num(c.get("Spread"), None)
        if ou_total is None and (c.get("O/U") or "").strip():
            ou_total = num(c.get("O/U"), None)
        if implied_tt is None and ou_total is not None and spread is not None:
            implied_tt = (ou_total - spread) / 2.0

        # Scale game-log FP by scoring environment (tonight implied team total vs team season PPG)
        log_team = (lg or {}).get("team") or team
        t_ppg = team_ppg.get(log_team) or team_ppg.get(team)
        log_fp = log_fp_raw
        if log_fp > 0 and implied_tt is not None and t_ppg and t_ppg > 40.0:
            env_ratio = max(0.78, min(1.22, implied_tt / t_ppg))
            log_fp = log_fp * (env_ratio ** 0.85)

        # External projection (best available sheet/prop source)
        if cheat_fp > 0:
            ext_fp, ext_src = (cheat_fp * 0.8 + final_fp * 0.2 if final_fp > 0 else cheat_fp), "cheat_sheet"
        elif cheat_comb > 0:
            ext_fp, ext_src = cheat_comb, "cheat_sheet_combined"
        elif final_fp > 0:
            ext_fp, ext_src = final_fp, "final_projections"
        elif props_fp > 0 and sheet_fp > 0:
            ext_fp, ext_src = props_fp * 0.7 + sheet_fp * 0.3, "props+projections"
        elif props_fp > 0:
            ext_fp, ext_src = props_fp, "props"
        elif sheet_fp > 0:
            ext_fp, ext_src = sheet_fp, "projections_sheet"
        else:
            ext_fp, ext_src = 0.0, ""

        # Live props share the existing 25% external leg when a prop exists.
        # No historical prop archive yet, so the prop does not get more than half of that leg
        # when a sheet projection is already the external source.
        if live_fp > 0:
            if ext_fp > 0 and ext_src not in ("props", "props+projections"):
                ext_fp = 0.5 * ext_fp + 0.5 * live_fp
                ext_src = (ext_src + "+live_props") if ext_src else "live_props"
            elif ext_fp <= 0:
                ext_fp, ext_src = live_fp, "live_props"
            elif ext_src in ("props", "props+projections"):
                ext_fp, ext_src = live_fp, "live_props"

        # Market / salary prior (calibrated out-of-sample on CBB DK slates)
        sal_fp = max(1.5, -7.0 + 4.35 * (eff_sal / 1000.0)) if eff_sal > 0 else 0.0
        sal_min = min(36.0, max(4.0, -1.4 + 4.15 * (eff_sal / 1000.0))) if eff_sal > 0 else 0.0

        # Minutes: prioritize EWMA(0.75) rolling game-log minutes (gp>=2) over sheet minutes
        # which frequently carry stale prior-season roles, plus gentle blowout adjustment for starters.
        f_min = num((f or {}).get("minutes"))
        s_min = num((s or {}).get("minutes"))
        sheet_min = f_min if f_min > 0 else (s_min if s_min > 0 else 0.0)
        sheet_msrc = "final_projections" if f_min > 0 else ("projections_sheet" if s_min > 0 else "")
        if lg and gp >= 2 and lg["minutes"] > 0:
            minutes, msrc = lg["minutes"], "game_log"
        elif lg and gp == 1 and lg["minutes"] > 0:
            fb_min = sheet_min if sheet_min > 0 else sal_min
            minutes = 0.5 * lg["minutes"] + 0.5 * fb_min if fb_min > 0 else lg["minutes"]
            msrc = "game_log+blend"
        elif sheet_min > 0:
            minutes, msrc = sheet_min, sheet_msrc
        elif sal_min > 0:
            minutes, msrc = sal_min, "salary_model"
        else:
            minutes, msrc = 0.0, ""

        if minutes >= 24.0 and spread is not None and abs(spread) > 10.0:
            minutes = max(2.0, minutes - min(2.5, 0.08 * (abs(spread) - 10.0)))
        if minutes > 0:
            minutes = min(40.0, max(2.0, minutes))

        # Fantasy points: out-of-sample validated blend of scoring-env-adjusted game logs,
        # market salary prior, and soft-clamped external sheet/prop projections.
        if gp >= 2 and log_fp > 0:
            eff_wl = 0.60 if gp >= 5 else 0.60 * (0.6 + 0.4 * gp / 5.0)
            if ext_fp > 0:
                if sal_fp > 0:
                    ref = (eff_wl * log_fp + 0.15 * sal_fp) / (eff_wl + 0.15)
                    clamped_ext = max(ref - 14.0, min(ref + 14.0, ext_fp))
                    fp = (eff_wl * log_fp + 0.15 * sal_fp + 0.25 * clamped_ext) / (eff_wl + 0.15 + 0.25)
                else:
                    clamped_ext = max(log_fp - 14.0, min(log_fp + 14.0, ext_fp))
                    fp = (eff_wl * log_fp + 0.25 * clamped_ext) / (eff_wl + 0.25)
                src = "blend(log+" + ext_src + ")"
            elif sal_fp > 0:
                eff_wl2 = 0.80 if gp >= 5 else 0.80 * (0.6 + 0.4 * gp / 5.0)
                fp = (eff_wl2 * log_fp + 0.20 * sal_fp) / (eff_wl2 + 0.20)
                src = "game_log_blend"
            else:
                fp, src = log_fp, "game_log"
        elif ext_fp > 0:
            if sal_fp > 0:
                fp = 0.70 * ext_fp + 0.30 * sal_fp
                src = "blend(sal+" + ext_src + ")"
            else:
                fp, src = ext_fp, ext_src
        elif gp == 1 and log_fp > 0:
            fp = (0.45 * log_fp + 0.55 * sal_fp) if sal_fp > 0 else log_fp
            src = "game_log_blend"
        elif minutes > 0 and sal_fp <= 0:
            fp, src = minutes * 0.62, "minutes_model"
        elif sal_fp > 0:
            env = max(0.88, min(1.14, (implied_tt or 74.0) / 74.0))
            fp, src = max(1.5, sal_fp * env), "salary_model"
        else:
            fp, src = 0.0, ""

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

        if (pts or reb or ast) and fp > 0:
            dk_raw = dk_cbb_fp(pts, reb, ast, stl, blk, tov, fg3)
            fd_raw = fd_cbb_fp(pts, reb, ast, stl, blk, tov)
            fd_fp = fp * max(0.85, min(1.10, fd_raw / dk_raw)) if dk_raw > 0 else fp * 0.97
        else:
            fd_fp = fp * 0.97

        # Merge injury status (cbb_injuries.csv + DraftKings Status)
        inj_rec = find_injury(injuries, name, team, log_team)
        dk_st = (r.get("Status") or "").strip().upper()
        merged_status = (inj_rec or {}).get("status") or dk_st
        inj_note = (inj_rec or {}).get("note") or ((inj_rec or {}).get("injury") or "")
        inj_src = (inj_rec or {}).get("source") or ("draftkings" if dk_st else "")
        is_confirmed_out = merged_status in OUT_STATUSES
        zero_reason = ""
        pre_out_minutes = minutes

        if is_confirmed_out:
            fp, fd_fp, minutes, floor, ceiling = 0.0, 0.0, 0.0, 0.0, 0.0
            zero_reason = "OUT"
        else:
            # Residual-calibrated Floor (~15th pct) / Ceiling (~85th pct)
            s_mod = math.sqrt(4.5 ** 2 + (0.28 * fp) ** 2)
            fp_std = num((lg or {}).get("fp_std"))
            sigma = (0.70 * s_mod + 0.30 * fp_std) if (gp >= 5 and fp_std > 0) else s_mod
            floor = max(0.0, fp - 1.25 * sigma)
            ceiling = max(floor + 2.0, fp + 1.15 * sigma) if fp > 0 else 0.0

        counts[src] += 1
        counts["min:" + (msrc or "none")] += 1
        per_id[did] = {
            "draftable_id": did, "name": name, "pos": pos, "team_dk": team_dk, "team": team,
            "log_team": log_team, "opp_dk": opp_dk, "opp": opp, "salary": salary, "is_cpt": is_cpt, "gt": gt,
            "slate_type": slate_type, "slate": r.get("Role") or "", "date": ds, "game": r.get("Game") or "", "start": r.get("Game Start Time") or "",
            "fp": round(fp, 2), "fd_fp": round(fd_fp, 2), "source": src,
            "minutes": round(minutes, 1), "pre_out_minutes": round(pre_out_minutes, 1), "minutes_source": msrc,
            "floor": round(floor, 2), "ceiling": round(ceiling, 2),
            "pts": round(pts, 2), "reb": round(reb, 2), "ast": round(ast, 2), "fg3m": round(fg3, 2),
            "stl": round(stl, 2), "blk": round(blk, 2), "tov": round(tov, 2),
            "log": lg, "final_match": f_how, "sheet_match": s_how,
            "status": merged_status, "injury_note": inj_note, "injury_source": inj_src,
            "zero_reason": zero_reason,
            "starter_rate_l5": (lg or {}).get("starter_rate_l5"),
            "cheat_implied": num(c.get("Implied FP")),
        }

    # ---- Teammate-absence redistribution (out-of-sample validated: share=0.25 same-pos)
    # When a rotation teammate is confirmed OUT or missed last 1-2 team games, redistribute 25% of
    # their expected minutes proportionally to active same-position teammates (capped +4 min, team <= 202).
    def _pos_group(x):
        p0 = (x.get("pos") or "").upper()
        if p0 in ("G", "F"):
            return p0
        lp = ((x.get("log") or {}).get("pos") or "").upper()
        return lp if lp in ("G", "F") else ("G" if "G" in p0 else "F")

    by_slate_team = defaultdict(list)
    for rec in per_id.values():
        if not rec["is_cpt"]:
            by_slate_team[(rec["slate"], rec["log_team"] or rec["team"])].append(rec)

    redist_bumps = 0
    for (slate_k, tm), grp in by_slate_team.items():
        # Missing minutes by position from confirmed OUT rotation players on this slate
        miss_pos = defaultdict(float)
        out_bks = set()
        for x in grp:
            if x["status"] in OUT_STATUSES and x["pre_out_minutes"] >= 10.0:
                miss_pos[_pos_group(x)] += x["pre_out_minutes"]
                out_bks.add(base_key(x["name"]))
        # Redistribute strictly for confirmed OUT rotation teammates on the slate
        if not any(v > 0 for v in miss_pos.values()):
            continue
        team_active_min = sum(x["minutes"] for x in grp if x["minutes"] > 0)
        headroom = max(0.0, 202.0 - team_active_min)
        for pos_g, miss_m in miss_pos.items():
            if miss_m <= 0:
                continue
            elig = [x for x in grp if x["minutes"] >= 8.0 and x["status"] not in OUT_STATUSES and x["status"] != "LIKELY OUT" and _pos_group(x) == pos_g]
            tot_m = sum(x["minutes"] for x in elig)
            if tot_m <= 0:
                continue
            pool_bump = min(0.25 * miss_m, headroom if headroom > 0 else 0.25 * miss_m)
            for x in elig:
                bump = min(4.0, pool_bump * (x["minutes"] / tot_m))
                if bump < 0.2:
                    continue
                old_m = x["minutes"]
                new_m = round(min(38.0, old_m + bump), 1)
                scale_fp = (new_m / old_m) ** 0.65 if old_m > 0 else 1.0
                x["minutes"] = new_m
                x["fp"] = round(x["fp"] * scale_fp, 2)
                x["fd_fp"] = round(x["fd_fp"] * scale_fp, 2)
                s_mod = math.sqrt(4.5 ** 2 + (0.28 * x["fp"]) ** 2)
                fp_std = num((x.get("log") or {}).get("fp_std"))
                gp_x = (x.get("log") or {}).get("gp", 0)
                sigma = (0.70 * s_mod + 0.30 * fp_std) if (gp_x >= 5 and fp_std > 0) else s_mod
                x["floor"] = round(max(0.0, x["fp"] - 1.25 * sigma), 2)
                x["ceiling"] = round(max(x["floor"] + 2.0, x["fp"] + 1.15 * sigma), 2)
                redist_bumps += 1
    # Sync boosted flex values to Showdown CPT rows of the same player+slate
    flex_by_sp = {(x["slate"], base_key(x["name"])): x for x in per_id.values() if not x["is_cpt"]}
    for x in per_id.values():
        if x["is_cpt"]:
            fx = flex_by_sp.get((x["slate"], base_key(x["name"])))
            if fx:
                for k in ("minutes", "fp", "fd_fp", "floor", "ceiling"):
                    x[k] = fx[k]
    if redist_bumps:
        print("Teammate-absence minutes redistribution applied to %d player-slate rows" % redist_bumps)

    # ---- ownership model per slate (classic sums to 800%, showdown CPT 100%, showdown flex 500%)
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
            cap = 80.0 if seat == "flex" else 70.0
            scores = []
            for x in group:
                sal = x["salary"] / 1.5 if x["is_cpt"] else x["salary"]
                fpv = x["fp"]
                if sal <= 0 or fpv <= 0:
                    scores.append((x, 0.0))
                    continue
                # Recalibrated on pre-lock classic ownership vs completed-contest actuals.
                # Projection and salary carry more of the signal than raw value;
                # the previous value-heavy score put 70% on cheap inflated projections.
                val = fpv / (sal / 1000.0)
                z = 0.22 * fpv + 0.30 * val + 0.30 * (sal / 1000.0)
                # The old upper clamp at z=8 made every high-projection player identical.
                # Classic keeps rising above z=8 so chalk separates. Showdown uses a
                # flatter curve because its small pool otherwise pushed UTIL toward 100%.
                if z < -8.0:
                    z = -8.0
                alpha = 0.25 if seat == "classic" else 0.10
                if z <= 8.0:
                    score = math.exp(z)
                else:
                    score = math.exp(8.0 + alpha * (z - 8.0))
                if seat != "classic" and score > 0:
                    score = score ** 0.45
                scores.append((x, score))
            # Allocate the seat target, and give any mass lost to the cap back to uncapped players
            # so classic sums to 800, showdown CPT to 100, and showdown UTIL/FLEX to 500.
            own_vals = [0.0] * len(scores)
            free = [i for i, (_, v) in enumerate(scores) if v > 0]
            remaining = float(target)
            while free and remaining > 1e-9:
                tot = sum(scores[i][1] for i in free)
                if tot <= 0:
                    break
                newly = [i for i in free if remaining * scores[i][1] / tot > cap + 1e-9]
                if not newly:
                    for i in free:
                        own_vals[i] = remaining * scores[i][1] / tot
                    break
                for i in newly:
                    own_vals[i] = cap
                    remaining -= cap
                    free.remove(i)
            gpp_vals = []
            cash_raw = []
            for (x, v), g_raw in zip(scores, own_vals):
                g = g_raw if v > 0 else 0.0
                gpp_vals.append(g)
                if g <= 0:
                    cash_raw.append(0.0)
                else:
                    # Smooth transition from 0.8x to 1.25x around 15% GPP ownership.
                    mult = 0.8 + 0.45 / (1.0 + math.exp(-(g - 15.0) / 3.0))
                    cash_raw.append(g * mult)
            # Cash keeps the chalk/value shape (1.25x at 15%+ GPP, 0.8x below),
            # then is renormalized to the same seat target. A hard 85% cash cap
            # without redistribution left showdown flex cash short of 500.
            cash_cap = 80.0 if seat == "flex" else 70.0
            cash_vals = [0.0] * len(cash_raw)
            free_c = [i for i, c in enumerate(cash_raw) if c > 0]
            remaining_c = float(target)
            while free_c and remaining_c > 1e-9:
                tot_c = sum(cash_raw[i] for i in free_c)
                if tot_c <= 0:
                    break
                newly_c = [i for i in free_c if remaining_c * cash_raw[i] / tot_c > cash_cap + 1e-9]
                if not newly_c:
                    for i in free_c:
                        cash_vals[i] = remaining_c * cash_raw[i] / tot_c
                    break
                for i in newly_c:
                    cash_vals[i] = cash_cap
                    remaining_c -= cash_cap
                    free_c.remove(i)
            for (x, v), g, csh in zip(scores, gpp_vals, cash_vals):
                g = round(g, 2) if v > 0 else 0.0
                csh = round(csh, 2) if v > 0 else 0.0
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
                "play_probability": 0.0 if x["zero_reason"] == "OUT" else (0.25 if x["status"] == "LIKELY OUT" else 1.0),
                "start_probability": x["starter_rate_l5"] if x["starter_rate_l5"] is not None else (0.8 if x["minutes"] >= 24 else 0.2),
                "starter_rate_l5": x["starter_rate_l5"],
                "fantasy_pts": x["fp"], "floor": x["floor"], "ceiling": x["ceiling"],
                "fd_fantasy_pts": x["fd_fp"],
                "pts": x["pts"], "reb": x["reb"], "ast": x["ast"], "stl": x["stl"], "blk": x["blk"],
                "tov": x["tov"], "fg3m": x["fg3m"], "dd_prob": 0.0, "td_prob": 0.0, "usage_rate": 0.0,
                "status": x["status"], "injury_note": x["injury_note"], "injury_source": x["injury_source"],
                "zero_reason": x["zero_reason"], "source": x["source"],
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

    # Per-slate ownership. The site-level classic/showdown blocks keep one value per
    # player and date, so a player on two slates would otherwise show the other slate.
    slate_meta = {}
    for did, x in per_id.items():
        role = x.get("slate") or ""
        date = x.get("date") or today.isoformat()
        sid = "%s|%s|%s" % ("showdown" if x["gt"] == "showdown" else "classic", date, role)
        meta = slate_meta.setdefault(sid, {
            "id": sid, "role": role, "date": date,
            "game_type": "showdown" if x["gt"] == "showdown" else "classic",
            "games": {}, "starts": [],
        })
        game = (x.get("game") or "").replace(" ", "")
        if "@" in game:
            away, home = game.split("@", 1)
            meta["games"][away + "@" + home] = {"away": away, "home": home}
        if x.get("start"):
            meta["starts"].append(x.get("start"))
        bk = base_key(x["name"])
        key = "%s|%s" % (date, bk)
        rec = players.get(key)
        if not rec:
            continue
        own = x.get("own") or {}
        for site in ("dk", "fd"):
            site_sid = site + "|" + sid
            blk = rec.setdefault("slates", {}).setdefault(site_sid, {})
            if x["gt"] == "classic":
                g, csh = own.get("classic", (0.0, 0.0))
                blk.update({"salary": x["salary"], "export_id": did, "fantasy_pts": x["fp"], "own_gpp": g, "own_cash": csh})
            elif x["is_cpt"]:
                g, csh = own.get("cpt", (0.0, 0.0))
                blk.update({"cpt_salary": x["salary"], "cpt_export_id": did, "own_cpt_gpp": g, "own_cpt_cash": csh})
            else:
                g, csh = own.get("flex", (0.0, 0.0))
                blk.update({"salary": x["salary"], "export_id": did, "fantasy_pts": x["fp"], "own_flex_gpp": g, "own_flex_cash": csh})

    def _iso_start(raw):
        m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})\s*([AP]M)", str(raw or ""), re.I)
        if not m:
            return ""
        mo, dy, yr, hh, mm, ap = m.groups()
        hh = int(hh) % 12
        if ap.upper() == "PM":
            hh += 12
        return "%s-%02d-%02dT%02d:%s:00-05:00" % (yr, int(mo), int(dy), hh, mm)

    slate_list = []
    for sid, meta in slate_meta.items():
        gm = re.search(r",\s*(\d+)\s+Games?", meta["role"], re.I)
        # Use the lock clock in the slate name. Afternoon/night slates can include
        # earlier games, so the earliest tip is not the clock the builder matches.
        role_clock = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", meta["role"], re.I)
        start_iso = ""
        if role_clock and meta["date"]:
            start_iso = _iso_start(meta["date"][5:7] + "/" + meta["date"][8:10] + "/" + meta["date"][:4] + " " + role_clock.group(1))
        if not start_iso and meta["starts"]:
            start_iso = _iso_start(sorted(meta["starts"], key=lambda raw: _iso_start(raw) or raw)[0])
        games = list(meta["games"].values())
        for site in ("dk", "fd"):
            slate_list.append({
                "id": site + "|" + sid,
                "site": site,
                "game_type": meta["game_type"],
                "date": meta["date"],
                "role": meta["role"],
                "game_count": int(gm.group(1)) if gm else len(games),
                "start_time": start_iso,
                "games": games,
                "main": False,
            })

    feed = {
        "updated": now.isoformat(), "schema": 2, "sport": "CBB",
        "dates": slate_dates or [today.isoformat()],
        "slates": slate_list, "players": players, "index": dict(index),
        "by_id": {did: {"fp": x["fp"], "minutes": x["minutes"], "source": x["source"],
                        "minutes_source": x["minutes_source"], "fd_fp": x["fd_fp"],
                        "floor": x["floor"], "ceiling": x["ceiling"],
                        "status": x["status"], "injury_note": x["injury_note"], "injury_source": x["injury_source"],
                        "starter_rate_l5": x["starter_rate_l5"],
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
