#!/usr/bin/env python3
"""
Build cbb_dvp.csv (Defense vs Position for G and F across season, l10, l5 windows)
from cbb_game_log.csv. Matches nba_dvp.csv schema for index.html.
"""

import csv
import os
from collections import defaultdict
from datetime import datetime

LOG_FILE = "cbb_game_log.csv"
OUT_FILE = "cbb_dvp.csv"
FIELDS = [
    "TEAM", "POS", "WINDOW", "GP", "APP", "MIN", "FPTS", "PTS",
    "OREB", "DREB", "REB", "AST", "STL", "BLK", "TOV", "PF",
    "FGM", "FGA", "FG3M", "FG3A", "FTM", "FTA", "PM",
]


def num(v):
    try:
        x = float(v)
        return x if x == x else 0.0
    except (TypeError, ValueError):
        return 0.0


def parse_opp(team, matchup):
    m = (matchup or "").strip()
    if " vs. " in m:
        parts = m.split(" vs. ")
    elif " @ " in m:
        parts = m.split(" @ ")
    else:
        return ""
    if len(parts) != 2:
        return ""
    a, b = parts[0].strip().upper(), parts[1].strip().upper()
    return b if team.upper() == a else a


def parse_date(s):
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except Exception:
            pass
    return datetime.min


def main():
    if not os.path.exists(LOG_FILE):
        print(f"{LOG_FILE} not found — writing empty {OUT_FILE}")
        with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=FIELDS).writeheader()
        return

    # opp -> pos -> list of (date, game_key, stats)
    by_opp_pos = defaultdict(lambda: defaultdict(list))
    with open(LOG_FILE, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            team = (r.get("TEAM") or "").upper()
            opp = parse_opp(team, r.get("MATCH UP"))
            if not opp:
                continue
            pos = (r.get("POS") or "G").upper()
            if pos not in ("G", "F"):
                pos = "G"
            dt = parse_date(r.get("GAME DATE") or "")
            gkey = f"{r.get('GAME DATE')}|{team}"
            by_opp_pos[opp][pos].append((dt, gkey, r))

    rows_out = []
    for opp in sorted(by_opp_pos.keys()):
        for pos in ("G", "F"):
            entries = by_opp_pos[opp].get(pos, [])
            if not entries:
                continue
            # Distinct games sorted newest first
            game_dates = {}
            for dt, gkey, _ in entries:
                game_dates[gkey] = dt
            ordered_games = [g for g, _ in sorted(game_dates.items(), key=lambda x: x[1], reverse=True)]

            for wname, limit in (("season", None), ("l10", 10), ("l5", 5)):
                keep_games = set(ordered_games[:limit] if limit else ordered_games)
                sub = [r for _, gk, r in entries if gk in keep_games]
                if not sub:
                    continue
                rows_out.append({
                    "TEAM": opp,
                    "POS": pos,
                    "WINDOW": wname,
                    "GP": len(keep_games),
                    "APP": len(sub),
                    "MIN": round(sum(num(r.get("MIN")) for r in sub), 1),
                    "FPTS": round(sum(num(r.get("FP")) for r in sub), 1),
                    "PTS": round(sum(num(r.get("PTS")) for r in sub), 1),
                    "OREB": round(sum(num(r.get("OREB")) for r in sub), 1),
                    "DREB": round(sum(num(r.get("DREB")) for r in sub), 1),
                    "REB": round(sum(num(r.get("REB")) for r in sub), 1),
                    "AST": round(sum(num(r.get("AST")) for r in sub), 1),
                    "STL": round(sum(num(r.get("STL")) for r in sub), 1),
                    "BLK": round(sum(num(r.get("BLK")) for r in sub), 1),
                    "TOV": round(sum(num(r.get("TOV")) for r in sub), 1),
                    "PF": round(sum(num(r.get("PF")) for r in sub), 1),
                    "FGM": round(sum(num(r.get("FGM")) for r in sub), 1),
                    "FGA": round(sum(num(r.get("FGA")) for r in sub), 1),
                    "FG3M": round(sum(num(r.get("3sPM")) for r in sub), 1),
                    "FG3A": round(sum(num(r.get("3PA")) for r in sub), 1),
                    "FTM": round(sum(num(r.get("FTM")) for r in sub), 1),
                    "FTA": round(sum(num(r.get("FTA")) for r in sub), 1),
                    "PM": 0.0,
                })

    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows_out)
    print(f"Wrote {len(rows_out)} DVP rows to {OUT_FILE}")


if __name__ == "__main__":
    main()
