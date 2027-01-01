#!/usr/bin/env python3
"""
Build cbb_stats.csv: one row per drafttable.csv row (Draftable ID), combining
projections_feed.json (by_id), the CHEAT SHEET, game odds (team-mapped), rolling game
logs and DVP.

All projections are written at 1x. Showdown CPT rows keep the base projection, the same
way nba-dfs-data does, because index.html applies the 1.5x captain multiplier itself
(scoringProj). Opponent, game and start time always come from drafttable.csv.
"""

import csv
import io
import json
import os
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo("America/New_York")
except Exception:
    EAST = timezone(timedelta(hours=-5))

from cbb_common import TeamResolver, base_key, num, dk_date_iso, opp_from_game


def load_prop_lines():
    """Median live prop line per (base name, ESPN team, market), plus a DK-implied FP."""
    path = "cbb_props.csv"
    grouped = defaultdict(lambda: defaultdict(list))
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            name = (r.get("player") or "").strip()
            market = (r.get("market") or "").strip().lower()
            team = (r.get("team") or "").strip().upper()
            line = num(r.get("line"))
            if name and market and line > 0:
                grouped[(base_key(name), team)][market].append(line)
    out = {}
    for key, mk in grouped.items():
        med = {}
        for m, vals in mk.items():
            vals = sorted(vals)
            med[m] = vals[len(vals)//2] if len(vals) % 2 else (vals[len(vals)//2 - 1] + vals[len(vals)//2]) / 2.0
        out[key] = med
    return out


def prop_display(markets):
    if not markets:
        return {}
    pts = num(markets.get("points"))
    reb = num(markets.get("reb"))
    ast = num(markets.get("ast"))
    pra = num(markets.get("pra"))
    pr = num(markets.get("pr"))
    pa = num(markets.get("pa"))
    if pts <= 0 and pr > 0 and reb > 0:
        pts = pr - reb
    if pts <= 0 and pa > 0 and ast > 0:
        pts = pa - ast
    if reb <= 0 and pr > 0 and pts > 0:
        reb = max(0.0, pr - pts)
    if ast <= 0 and pa > 0 and pts > 0:
        ast = max(0.0, pa - pts)
    if pra <= 0 and pts > 0 and reb > 0 and ast > 0:
        pra = pts + reb + ast
    fg3 = num(markets.get("3pm"))
    fp = 0.0
    if pts > 0:
        fp = pts + 0.5 * fg3 + 1.25 * max(reb, 0.0) + 1.5 * max(ast, 0.0)
    return {
        "pts": pts, "reb": reb, "ast": ast, "fg3": fg3, "pra": pra, "fp": fp,
    }


OUT_FILE = "cbb_stats.csv"
SHEET_CHEAT_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSlih5zVh4Cc8lD9adZlavkQ3cGIRubL0likj4LYyhuTtdpnnZ-BodsJVBCiQa2HC8kkSNYfGaywd6P/"
    "pub?gid=585863704&single=true&output=csv"
)

HEADERS = [
    "Player Name", "Position", "Team", "Opp", "Slate Type", "Date", "Role",
    "Salary", "Draftable ID", "Projected FP", "Combined FP", "Value", "Implied FP",
    "Points", "Rebounds", "Assists", "Threes", "Blocks", "Steals", "Turnovers",
    "PointsReboundsAssists", "PointsRebounds", "PointsAssists", "ReboundsAssists", "BlocksSteals",
    "Projected Minutes", "MIN Avg", "Minutes L5", "Minutes L10", "Minutes Season", "Games Played",
    "Floor", "Ceiling", "DraftKings", "FanDuel", "Spread", "O/U", "Fav", "Team Total",
    "Ownership", "Cash Ownership", "Headshot URL", "Game Start Time", "Tournament",
    "Injury Status", "DVP Rank", "DvP Projection", "Source", "Minutes Source",
    "Injury Note", "Injury Source", "Starter Rate L5",
    "Prop Points", "Prop Rebounds", "Prop Assists", "Prop Threes", "Prop PRA", "Prop FP",
]


def load_cheat():
    try:
        req = urllib.request.Request(SHEET_CHEAT_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8", errors="replace")
        return {str(x.get("Draftable ID") or "").strip(): x for x in csv.DictReader(io.StringIO(text))}
    except Exception as e:
        print("CHEAT SHEET fetch failed (continuing without it):", e)
        return {}


def utc_to_eastern_date(s):
    try:
        utc = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return utc.astimezone(EAST).date().isoformat()
    except Exception:
        return ""


def load_odds():
    """(espn team, eastern date) -> odds. Keyed by date so a team's next game
    (often without lines yet) never overwrites the slate game's odds."""
    out = {}
    if not os.path.exists("cbb_odds.csv"):
        return out
    with open("cbb_odds.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            ds = utc_to_eastern_date(r.get("commence_time"))
            for side in ("home", "away"):
                ab = (r.get(side + "_abbr") or "").upper()
                if not ab:
                    continue
                rec = {
                    "spread": r.get("spread_" + side) or "",
                    "total": r.get("total") or "",
                    "implied": r.get("implied_" + side) or "",
                }
                key = (ab, ds)
                prev = out.get(key)
                if prev is None or (prev["total"] == "" and rec["total"] != ""):
                    out[key] = rec
    return out


def odds_for(odds, team, ds):
    if (team, ds) in odds:
        return odds[(team, ds)]
    # Late West Coast tips can land on the next UTC day; try neighbours only if exact missing.
    try:
        d = datetime.fromisoformat(ds).date()
        for off in (1, -1):
            k = (team, (d + timedelta(days=off)).isoformat())
            if k in odds and odds[k]["total"] != "":
                return odds[k]
    except Exception:
        pass
    return {}


def load_log_positions():
    """base name -> most common G/F position in cbb_game_log.csv (for showdown rows)."""
    votes = defaultdict(lambda: defaultdict(int))
    if os.path.exists("cbb_game_log.csv"):
        with open("cbb_game_log.csv", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                pos = (r.get("POS") or "").upper()
                if pos in ("G", "F"):
                    votes[base_key(r.get("PLAYER"))][pos] += 1
    return {k: max(v.items(), key=lambda x: x[1])[0] for k, v in votes.items()}


def load_dvp():
    """(espn team, pos) -> season FP allowed per game, plus rank."""
    table = {}
    if not os.path.exists("cbb_dvp.csv"):
        return table, {}
    rows = []
    with open("cbb_dvp.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("WINDOW") != "season":
                continue
            gp = num(r.get("GP"))
            if gp <= 0:
                continue
            rows.append((r["TEAM"].upper(), r["POS"].upper(), num(r.get("FPTS")) / gp))
    d1 = set()
    try:
        d1 = {str(t).upper() for t in (json.load(open("cbb_schedule.json", encoding="utf-8")).get("d1_teams") or [])}
    except Exception:
        d1 = set()
    ranks = {}
    for pos in ("G", "F"):
        pool = [x for x in rows if x[1] == pos]
        di = [x for x in pool if x[0] in d1]
        base = di if len(di) >= 50 else pool
        sub = sorted(base, key=lambda x: -x[2])
        for i, (team, _p, fpg) in enumerate(sub, 1):
            ranks[(team, pos)] = (i, len(sub))
        for team, _p, fpg in pool:
            if (team, pos) not in ranks:
                ranks[(team, pos)] = (min(len(sub), sum(1 for x in sub if x[2] > fpg) + 1), len(sub))
    for team, pos, fpg in rows:
        table[(team, pos)] = fpg
    return table, ranks


def dvp_pos(pos):
    toks = [t for t in (pos or "").upper().replace("/", " ").split() if t]
    if "G" in toks:
        return "G"
    if "F" in toks or "C" in toks:
        return "F"
    return ""


def fmt(v, nd=2):
    if v is None or v == "":
        return ""
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return ""


def main():
    if not os.path.exists("drafttable.csv"):
        print("drafttable.csv missing - skipping enrichment.")
        return 0
    dt = list(csv.DictReader(open("drafttable.csv", encoding="utf-8")))
    feed = {}
    if os.path.exists("projections_feed.json"):
        feed = json.load(open("projections_feed.json", encoding="utf-8"))
    by_id = feed.get("by_id") or {}
    by_name = {}
    for rec in (feed.get("players") or {}).values():
        by_name.setdefault(rec.get("base") or base_key(rec.get("name")), rec)

    tr = TeamResolver()
    tr.learn_from_drafttable(dt)
    cheat = load_cheat()
    odds = load_odds()
    dvp, dvp_ranks = load_dvp()
    prop_lines = load_prop_lines()

    # Position lookup for showdown rows (CPT/UTIL) from classic rows or logs.
    classic_pos = {}
    for r in dt:
        if r.get("Slate Type") == "Classic":
            classic_pos.setdefault(base_key(r.get("Player Name")), (r.get("Position") or "").upper())
    log_pos = load_log_positions()
    pos_by_name = {}
    for r in dt:
        p0 = (r.get("Position") or "").upper()
        if p0 not in ("CPT", "UTIL"):
            pos_by_name.setdefault(base_key(r.get("Player Name")), p0)

    out = []
    dt_rows = []
    stats = defaultdict(int)
    for r in dt:
        did = str(r.get("Draftable ID") or "").strip()
        name = (r.get("Player Name") or "").strip()
        if not did or not name:
            continue
        pos = (r.get("Position") or "").upper()
        team_dk = (r.get("Team") or "").upper()
        game = r.get("Game") or ""
        opp_dk = opp_from_game(team_dk, game)
        ds = dk_date_iso(r.get("Game Start Time"))
        team = tr.dk_to_espn(team_dk, ds)
        opp = tr.dk_to_espn(opp_dk, ds)
        sal = int(num(r.get("Salary")))
        slate_type = r.get("Slate Type") or "Classic"
        is_cpt = pos == "CPT"
        bk = base_key(name)

        b = by_id.get(did) or {}
        n = by_name.get(bk) or {}
        inj_status = (b.get("status") or n.get("status") or r.get("Status") or "").strip()
        inj_note = (b.get("injury_note") or n.get("injury_note") or "").strip()
        inj_source = (b.get("injury_source") or n.get("injury_source") or "").strip()
        sr5 = b.get("starter_rate_l5") if b.get("starter_rate_l5") is not None else n.get("starter_rate_l5")
        is_out = inj_status.upper() in ("OUT", "O", "IR", "IL", "SUSP", "SUSPENDED")
        if is_out:
            fp, fd_fp, minutes, floor, ceiling = 0.0, 0.0, 0.0, 0.0, 0.0
        else:
            fp = num(b.get("fp")) or num(n.get("fantasy_pts"))
            fd_fp = num(b.get("fd_fp")) or num(n.get("fd_fantasy_pts"))
            minutes = num(b.get("minutes")) or num(n.get("minutes"))
            floor = num(b.get("floor")) or num(n.get("floor"))
            ceiling = num(b.get("ceiling")) or num(n.get("ceiling"))
        c = cheat.get(did) or {}

        own = b.get("own") or {}
        if slate_type.startswith("Showdown"):
            g, csh = (own.get("cpt") if is_cpt else own.get("flex")) or [0, 0]
        else:
            g, csh = own.get("classic") or [0, 0]
        if not g:
            if slate_type.startswith("Showdown"):
                g = num(n.get("ownership_cpt_gpp_dk" if is_cpt else "ownership_flex_gpp_dk"))
                csh = num(n.get("ownership_cpt_cash_dk" if is_cpt else "ownership_flex_cash_dk"))
            else:
                g = num(n.get("ownership_gpp_dk"))
                csh = num(n.get("ownership_cash_dk"))

        pts, reb, ast = num(n.get("pts")), num(n.get("reb")), num(n.get("ast"))
        fg3, stl, blk, tov = num(n.get("fg3m")), num(n.get("stl")), num(n.get("blk")), num(n.get("tov"))

        od = odds_for(odds, team, ds)
        spread = od.get("spread", "")
        total = od.get("total", "")
        if spread == "" and (c.get("Spread") or "").strip():
            spread = c.get("Spread")
            stats["odds_sheet"] += 1
        if total == "" and (c.get("O/U") or "").strip():
            total = c.get("O/U")
        fav = ""
        if spread != "":
            fav = "Yes" if num(spread) < 0 else "No"
        if spread != "":
            stats["odds"] += 1

        base_pos = pos if pos not in ("CPT", "UTIL") else (pos_by_name.get(bk) or log_pos.get(bk) or "")
        dp = dvp_pos(base_pos)
        rank = ""
        dvp_proj = ""
        if dp and (opp, dp) in dvp_ranks:
            rank = dvp_ranks[(opp, dp)][0]
            dvp_proj = round(dvp[(opp, dp)], 2)
            stats["dvp"] += 1

        eff_sal = sal / 1.5 if is_cpt else sal
        value = round(fp / (eff_sal / 1000.0), 2) if eff_sal > 0 and fp > 0 else 0.0
        if fp > 0:
            stats["proj"] += 1
        if minutes > 0:
            stats["minutes"] += 1

        combined = num(c.get("Combined FP"))
        implied = num(c.get("Implied FP")) or fp

        dt_rows.append(r)
        out.append({
            "Player Name": name,
            "Position": pos,
            "Team": team_dk,
            "Opp": opp_dk,
            "Slate Type": slate_type,
            "Date": r.get("Date") or "",
            "Role": r.get("Role") or "",
            "Salary": sal,
            "Draftable ID": did,
            "Projected FP": round(fp, 2),
            "Combined FP": round(combined, 2) if combined > 0 else round(fp, 2),
            "Value": value,
            "Implied FP": round(implied, 2),
            "Points": fmt(pts), "Rebounds": fmt(reb), "Assists": fmt(ast), "Threes": fmt(fg3),
            "Blocks": fmt(blk), "Steals": fmt(stl), "Turnovers": fmt(tov),
            "PointsReboundsAssists": fmt(pts + reb + ast) if (pts or reb or ast) else "",
            "PointsRebounds": fmt(pts + reb) if (pts or reb) else "",
            "PointsAssists": fmt(pts + ast) if (pts or ast) else "",
            "ReboundsAssists": fmt(reb + ast) if (reb or ast) else "",
            "BlocksSteals": fmt(blk + stl) if (blk or stl) else "",
            "Projected Minutes": fmt(minutes, 1),
            "MIN Avg": fmt(minutes, 1),
            "Minutes L5": fmt(n.get("minutes_l5"), 1),
            "Minutes L10": fmt(n.get("minutes_l10"), 1),
            "Minutes Season": fmt(n.get("minutes_season"), 1),
            "Games Played": n.get("games_played", ""),
            "Floor": fmt(floor),
            "Ceiling": fmt(ceiling),
            "DraftKings": round(fp, 2),
            "FanDuel": round(fd_fp, 2),
            "Spread": spread,
            "O/U": total,
            "Fav": fav,
            "Team Total": od.get("implied", ""),
            "Ownership": fmt(g),
            "Cash Ownership": fmt(csh),
            "Headshot URL": r.get("Player Image") or "",
            "Game Start Time": r.get("Game Start Time") or "",
            "Tournament": game,
            "Injury Status": inj_status,
            "DVP Rank": rank,
            "DvP Projection": dvp_proj,
            "Source": b.get("source") or n.get("source") or "",
            "Minutes Source": b.get("minutes_source") or n.get("minutes_source") or "",
            "Injury Note": inj_note,
            "Injury Source": inj_source,
            "Starter Rate L5": fmt(sr5, 2) if sr5 is not None else "",
            "Prop Points": "",
            "Prop Rebounds": "",
            "Prop Assists": "",
            "Prop Threes": "",
            "Prop PRA": "",
            "Prop FP": "",
        })
        mk = prop_lines.get((base_key(name), team))
        disp = prop_display(mk)
        if disp:
            out[-1]["Prop Points"] = fmt(disp["pts"]) if disp["pts"] > 0 else ""
            out[-1]["Prop Rebounds"] = fmt(disp["reb"]) if disp["reb"] > 0 else ""
            out[-1]["Prop Assists"] = fmt(disp["ast"]) if disp["ast"] > 0 else ""
            out[-1]["Prop Threes"] = fmt(disp["fg3"]) if disp["fg3"] > 0 else ""
            out[-1]["Prop PRA"] = fmt(disp["pra"]) if disp["pra"] > 0 else ""
            out[-1]["Prop FP"] = fmt(disp["fp"]) if disp["fp"] > 0 else ""

    # Game-level odds: when live odds are missing, a sheet line on any player in the game
    # fills the rest of that game (opponent gets the opposite spread, same total).
    games = defaultdict(list)
    for row, src in zip(out, dt_rows):
        games[(row["Tournament"], row["Game Start Time"])].append(row)
    filled = 0
    for (_g, _t), grp in games.items():
        totals = [num(x["O/U"]) for x in grp if x["O/U"] != "" and num(x["O/U"]) > 60]
        if not totals:
            continue
        total = sorted(totals)[len(totals) // 2]
        spreads = defaultdict(list)
        for x in grp:
            if x["Spread"] != "":
                spreads[x["Team"]].append(num(x["Spread"]))
        team_spread = {t: sorted(v)[len(v) // 2] for t, v in spreads.items() if v}
        teams = {x["Team"] for x in grp}
        if len(team_spread) == 1 and len(teams) == 2:
            t0, sp = next(iter(team_spread.items()))
            other = next(t for t in teams if t != t0)
            team_spread[other] = -sp
        for x in grp:
            if x["O/U"] == "":
                x["O/U"] = round(total, 1)
                filled += 1
            if x["Spread"] == "" and x["Team"] in team_spread:
                x["Spread"] = round(team_spread[x["Team"]], 1)
            if x["Spread"] != "" and x["Fav"] == "":
                x["Fav"] = "Yes" if num(x["Spread"]) < 0 else "No"
            if x["Team Total"] == "" and x["Spread"] != "":
                x["Team Total"] = round((num(x["O/U"]) - num(x["Spread"])) / 2.0, 2)
    if filled:
        print("Filled game odds from sheet lines for %d rows" % filled)

    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HEADERS)
        w.writeheader()
        w.writerows(out)
    stats["odds"] = sum(1 for x in out if x["O/U"] != "")
    n = len(out) or 1
    print("Wrote %d rows to %s | projection>0: %d (%.1f%%) | minutes>0: %d (%.1f%%) | odds: %d (%.1f%%) | dvp: %d (%.1f%%)" % (
        len(out), OUT_FILE, stats["proj"], 100 * stats["proj"] / n, stats["minutes"], 100 * stats["minutes"] / n,
        stats["odds"], 100 * stats["odds"] / n, stats["dvp"], 100 * stats["dvp"] / n))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
