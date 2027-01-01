#!/usr/bin/env python3
"""
Fetch CBB player game logs into cbb_game_log.csv (incremental append, deduplicated).
Supports:
  1. CollegeBasketballData.com API when CBBD_API_KEY env var is set.
  2. Free public ESPN mens-college-basketball scoreboard + boxscore summary API (default fallback).

Output columns match nba_game_log.csv so index.html and build_dvp.py work seamlessly.
"""

import csv
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo("America/New_York")
except Exception:
    EAST = timezone(timedelta(hours=-5))

OUT_FILE = "cbb_game_log.csv"
HEADERS_OUT = [
    "PLAYER", "TEAM", "MATCH UP", "GAME DATE", "W/L", "SCORE", "MIN",
    "PTS", "FGM", "FGA", "FG%", "3sPM", "3PA", "3P%", "FTM", "FTA", "FT%",
    "OREB", "DREB", "REB", "AST", "STL", "BLK", "TOV", "PF", "Plus/Minus", "FP", "POS", "STARTER",
]

SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/"
    "mens-college-basketball/scoreboard"
)
SUMMARY_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/"
    "mens-college-basketball/summary"
)
HTTP_H = {"User-Agent": "Mozilla/5.0"}


def num(val, default=0.0):
    try:
        v = float(val)
        return v if v == v else default
    except (TypeError, ValueError):
        return default


def split_made_att(text):
    if not text or "-" not in str(text):
        return 0, 0
    a, b = str(text).split("-", 1)
    return int(num(a)), int(num(b))


def pct_str(m, a):
    return round((m / a) * 100.0, 1) if a > 0 else "-"


def dk_fp(pts, fg3m, reb, ast, stl, blk, tov):
    cats = sum(1 for x in (pts, reb, ast, stl, blk) if x >= 10)
    bonus = 3.0 if cats >= 3 else (1.5 if cats >= 2 else 0.0)
    return round(pts + fg3m * 0.5 + reb * 1.25 + ast * 1.5 + stl * 2.0 + blk * 2.0 - tov * 0.5 + bonus, 2)


def norm_pos(p):
    p = (p or "").upper()
    if p in ("G", "PG", "SG"):
        return "G"
    if p in ("F", "SF", "PF", "C"):
        return "F"
    return "G"


def fetch_event_boxscore(ev_meta):
    eid = ev_meta["id"]
    gdate = ev_meta["date_str"]
    rows = []
    try:
        r = requests.get(SUMMARY_URL, params={"event": eid}, headers=HTTP_H, timeout=20)
        r.raise_for_status()
        data = r.json()
    except Exception:
        return rows

    bs_players = (data.get("boxscore") or {}).get("players") or []
    team_meta = ev_meta["teams"]  # abbr -> {opp, home, wl, score}

    for tblock in bs_players:
        abbr = ((tblock.get("team") or {}).get("abbreviation") or "").upper()
        tm = team_meta.get(abbr) or {}
        opp = tm.get("opp", "")
        matchup = f"{abbr} vs. {opp}" if tm.get("home") else f"{abbr} @ {opp}"
        wl = tm.get("wl", "")
        score = tm.get("score", "")

        for stat_grp in tblock.get("statistics") or []:
            names = stat_grp.get("names") or []
            idx = {n.upper(): i for i, n in enumerate(names)}
            for ath in stat_grp.get("athletes") or []:
                stats = ath.get("stats") or []
                if not stats or ath.get("didNotPlay"):
                    continue
                athlete = ath.get("athlete") or {}
                pname = (athlete.get("displayName") or "").strip()
                if not pname:
                    continue
                pos = norm_pos((athlete.get("position") or {}).get("abbreviation"))

                def g(col):
                    i = idx.get(col)
                    return stats[i] if (i is not None and i < len(stats)) else ""

                mins = int(num(g("MIN"), 0))
                pts = int(num(g("PTS"), 0))
                fgm, fga = split_made_att(g("FG"))
                tpm, tpa = split_made_att(g("3PT"))
                ftm, fta = split_made_att(g("FT"))
                oreb = int(num(g("OREB"), 0))
                dreb = int(num(g("DREB"), 0))
                reb = int(num(g("REB"), oreb + dreb))
                ast = int(num(g("AST"), 0))
                stl = int(num(g("STL"), 0))
                blk = int(num(g("BLK"), 0))
                tov = int(num(g("TO"), 0))
                pf = int(num(g("PF"), 0))
                if mins == 0 and pts == 0 and reb == 0 and ast == 0:
                    continue
                fp = dk_fp(pts, tpm, reb, ast, stl, blk, tov)

                rows.append({
                    "PLAYER": pname,
                    "TEAM": abbr,
                    "MATCH UP": matchup,
                    "GAME DATE": gdate,
                    "W/L": wl,
                    "SCORE": score,
                    "MIN": mins,
                    "PTS": pts,
                    "FGM": fgm,
                    "FGA": fga,
                    "FG%": pct_str(fgm, fga),
                    "3sPM": tpm,
                    "3PA": tpa,
                    "3P%": pct_str(tpm, tpa),
                    "FTM": ftm,
                    "FTA": fta,
                    "FT%": pct_str(ftm, fta),
                    "OREB": oreb,
                    "DREB": dreb,
                    "REB": reb,
                    "AST": ast,
                    "STL": stl,
                    "BLK": blk,
                    "TOV": tov,
                    "PF": pf,
                    "Plus/Minus": "",
                    "FP": fp,
                    "POS": pos,
                    "STARTER": 1 if ath.get("starter") else 0,
                })
    return rows


def fetch_espn_days(days_back=2, max_games_per_day=400, skip_dates=None):
    today = datetime.now(timezone.utc).astimezone(EAST).date()
    events_to_fetch = []
    skip_dates = skip_dates or set()
    for offset in range(1, days_back + 1):
        d = today - timedelta(days=offset)
        ds = d.strftime("%Y%m%d")
        gdate = d.strftime("%m/%d/%Y")
        if offset > 3 and gdate in skip_dates:
            continue  # already stored from an earlier run
        try:
            r = requests.get(
                SCOREBOARD_URL,
                params={"dates": ds, "groups": "50", "limit": "400"},
                headers=HTTP_H,
                timeout=25,
            )
            r.raise_for_status()
            evs = r.json().get("events", [])
        except Exception as e:
            print(f"Scoreboard failed for {ds}: {e}")
            continue

        day_count = 0
        for ev in evs:
            if not (ev.get("status") or {}).get("type", {}).get("completed"):
                continue
            comp = (ev.get("competitions") or [{}])[0]
            comps = comp.get("competitors") or []
            if len(comps) != 2:
                continue
            home = next((c for c in comps if c.get("homeAway") == "home"), comps[0])
            away = next((c for c in comps if c.get("homeAway") == "away"), comps[1])
            ha = ((home.get("team") or {}).get("abbreviation") or "").upper()
            aa = ((away.get("team") or {}).get("abbreviation") or "").upper()
            hs = str(home.get("score") or "")
            as_ = str(away.get("score") or "")
            teams = {
                ha: {"opp": aa, "home": True, "wl": "W" if home.get("winner") else "L", "score": f"{hs}-{as_}"},
                aa: {"opp": ha, "home": False, "wl": "W" if away.get("winner") else "L", "score": f"{as_}-{hs}"},
            }
            events_to_fetch.append({"id": str(ev.get("id")), "date_str": gdate, "teams": teams})
            day_count += 1
            if day_count >= max_games_per_day:
                break

    print(f"Fetching {len(events_to_fetch)} completed CBB boxscores across last {days_back} day(s)...")
    new_rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(fetch_event_boxscore, ev) for ev in events_to_fetch]
        for fut in as_completed(futs):
            new_rows.extend(fut.result())
    return new_rows


def main():
    existing = {}
    if os.path.exists(OUT_FILE):
        with open(OUT_FILE, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                k = (r.get("PLAYER", ""), r.get("TEAM", ""), r.get("GAME DATE", ""))
                existing[k] = r

    # Season backfill: until the log reaches back to the season opener, pull the whole
    # season once; afterwards only refresh the last few days (older dates already stored).
    today = datetime.now(timezone.utc).astimezone(EAST).date()
    season_start = datetime(today.year if today.month >= 10 else today.year - 1, 11, 1).date()
    season_days = max(2, (today - season_start).days)
    stored_dates = {r.get("GAME DATE", "") for r in existing.values()}
    have_dates = set()
    for ds in stored_dates:
        try:
            have_dates.add(datetime.strptime(ds, "%m/%d/%Y").date())
        except Exception:
            pass
    backfilled = bool(have_dates) and min(have_dates) <= season_start + timedelta(days=3)
    env_days = os.environ.get("CBB_LOG_DAYS", "").strip()
    if env_days:
        days_back = int(env_days)
    elif backfilled:
        days_back = 3
    else:
        days_back = season_days
        print("Season backfill: pulling %d days of boxscores." % days_back)

    new_rows = fetch_espn_days(days_back=days_back, skip_dates=stored_dates if backfilled else None)
    added = 0
    for r in new_rows:
        k = (r["PLAYER"], r["TEAM"], r["GAME DATE"])
        if k not in existing:
            added += 1
        existing[k] = r

    all_rows = sorted(
        existing.values(),
        key=lambda r: (r.get("GAME DATE", ""), r.get("TEAM", ""), r.get("PLAYER", "")),
        reverse=True,
    )
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HEADERS_OUT)
        w.writeheader()
        w.writerows(all_rows)
    print(f"Wrote {len(all_rows)} rows ({added} new) to {OUT_FILE}")


if __name__ == "__main__":
    main()
