#!/usr/bin/env python3
"""
Build cbb_stats.csv combining drafttable.csv + projections_feed.json + cbb_odds.csv +
Google Sheet props & projections + cbb_dvp.csv.
Matches the STATS_URL column contract expected by index.html.
"""

import csv
import io
import json
import os
import re
import unicodedata
import urllib.request
from collections import defaultdict

OUT_FILE = "cbb_stats.csv"
SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\b")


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
        v = float(val)
        return v if v == v else default
    except (TypeError, ValueError):
        return default


def load_feed():
    if not os.path.exists("projections_feed.json"):
        return {}
    data = json.load(open("projections_feed.json", encoding="utf-8"))
    by_bk = {}
    for rec in (data.get("players") or {}).values():
        bk = rec.get("base") or base_key(rec.get("name"))
        if bk:
            by_bk[bk] = rec
    return by_bk


def load_odds():
    if not os.path.exists("cbb_odds.csv"):
        return {}
    by_abbr = {}
    with open("cbb_odds.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            ha = (r.get("home_abbr") or "").upper()
            aa = (r.get("away_abbr") or "").upper()
            sh = num(r.get("spread_home"), None)
            sa = num(r.get("spread_away"), None)
            tot = num(r.get("total"), None)
            if ha:
                by_abbr[ha] = {
                    "spread": "" if sh is None else sh,
                    "ou": "" if tot is None else tot,
                    "fav": "Yes" if (sh is not None and sh < 0) else ("No" if sh is not None else ""),
                    "implied": num(r.get("implied_home"), 0.0),
                }
            if aa:
                by_abbr[aa] = {
                    "spread": "" if sa is None else sa,
                    "ou": "" if tot is None else tot,
                    "fav": "Yes" if (sa is not None and sa < 0) else ("No" if sa is not None else ""),
                    "implied": num(r.get("implied_away"), 0.0),
                }
    return by_abbr


def get_opp(team, game):
    parts = [p.strip().upper() for p in (game or "").split("@")]
    if len(parts) != 2:
        return ""
    return parts[1] if team.upper() == parts[0] else (parts[0] if team.upper() == parts[1] else "")


def main():
    if not os.path.exists("drafttable.csv"):
        print("drafttable.csv missing — skipping cbb_stats.csv enrichment.")
        return

    feed = load_feed()
    odds = load_odds()

    headers = [
        "Player Name", "Position", "Team", "Opp", "Slate Type", "Date", "Role",
        "Salary", "Draftable ID", "Projected FP", "Combined FP", "Value", "Implied FP",
        "Points", "Rebounds", "Assists", "Threes", "Blocks", "Steals", "Turnovers",
        "PointsReboundsAssists", "PointsRebounds", "PointsAssists", "ReboundsAssists", "BlocksSteals",
        "Projected Minutes", "MIN Avg", "Floor", "Ceiling",
        "DraftKings", "FanDuel", "Spread", "O/U", "Fav",
        "Ownership", "Cash Ownership", "Headshot URL", "Game Start Time", "Tournament",
        "Injury Status", "Source",
    ]

    rows_out = []
    with open("drafttable.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            name = (r.get("Player Name") or "").strip()
            if not name:
                continue
            pos = (r.get("Position") or "").upper()
            team = (r.get("Team") or "").upper()
            game = r.get("Game") or ""
            opp = get_opp(team, game)
            slate_type = r.get("Slate Type") or "Classic"
            sal = int(num(r.get("Salary"), 0))
            bk = base_key(name)
            rec = feed.get(bk) or {}
            od = odds.get(team) or {}

            base_fp = num(rec.get("fantasy_pts"), 0.0)
            is_cpt = pos == "CPT"
            proj_fp = round(base_fp * 1.5, 2) if is_cpt else round(base_fp, 2)
            val = round(proj_fp / (sal / 1000.0), 2) if sal > 0 and proj_fp > 0 else 0.0

            pts = num(rec.get("pts"), 0.0)
            reb = num(rec.get("reb"), 0.0)
            ast = num(rec.get("ast"), 0.0)
            fg3m = num(rec.get("fg3m"), 0.0)
            blk = num(rec.get("blk"), 0.0)
            stl = num(rec.get("stl"), 0.0)
            tov = num(rec.get("tov"), 0.0)
            mins = num(rec.get("minutes"), 0.0)

            fd_fp = round(max(0.0, pts + reb * 1.2 + ast * 1.5 + stl * 3.0 + blk * 3.0 - tov), 2)
            if fd_fp == 0 and base_fp > 0:
                fd_fp = round(base_fp * 0.96, 2)

            if slate_type.startswith("Showdown"):
                own_gpp = num(rec.get("ownership_cpt_gpp_dk" if is_cpt else "ownership_flex_gpp_dk"), 0.0)
                own_cash = num(rec.get("ownership_cpt_cash_dk" if is_cpt else "ownership_flex_cash_dk"), 0.0)
            else:
                own_gpp = num(rec.get("ownership_gpp_dk"), 0.0)
                own_cash = num(rec.get("ownership_cash_dk"), 0.0)

            rows_out.append({
                "Player Name": name,
                "Position": pos,
                "Team": team,
                "Opp": opp,
                "Slate Type": slate_type,
                "Date": r.get("Date") or "",
                "Role": r.get("Role") or "",
                "Salary": sal,
                "Draftable ID": r.get("Draftable ID") or "",
                "Projected FP": proj_fp,
                "Combined FP": proj_fp,
                "Value": val,
                "Implied FP": base_fp,
                "Points": pts,
                "Rebounds": reb,
                "Assists": ast,
                "Threes": fg3m,
                "Blocks": blk,
                "Steals": stl,
                "Turnovers": tov,
                "PointsReboundsAssists": round(pts + reb + ast, 2) if (pts or reb or ast) else "",
                "PointsRebounds": round(pts + reb, 2) if (pts or reb) else "",
                "PointsAssists": round(pts + ast, 2) if (pts or ast) else "",
                "ReboundsAssists": round(reb + ast, 2) if (reb or ast) else "",
                "BlocksSteals": round(blk + stl, 2) if (blk or stl) else "",
                "Projected Minutes": mins,
                "MIN Avg": mins,
                "Floor": round(num(rec.get("floor"), 0.0) * (1.5 if is_cpt else 1.0), 2),
                "Ceiling": round(num(rec.get("ceiling"), 0.0) * (1.5 if is_cpt else 1.0), 2),
                "DraftKings": proj_fp,
                "FanDuel": round(fd_fp * (1.5 if is_cpt else 1.0), 2),
                "Spread": od.get("spread", ""),
                "O/U": od.get("ou", ""),
                "Fav": od.get("fav", ""),
                "Ownership": own_gpp,
                "Cash Ownership": own_cash,
                "Headshot URL": r.get("Player Image") or "",
                "Game Start Time": r.get("Game Start Time") or "",
                "Tournament": r.get("Tournament") or "",
                "Injury Status": r.get("Status") or rec.get("status") or "",
                "Source": rec.get("source") or "",
            })

    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        w.writerows(rows_out)
    print(f"Wrote {len(rows_out)} enriched rows to {OUT_FILE}")


if __name__ == "__main__":
    main()
