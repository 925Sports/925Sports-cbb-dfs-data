#!/usr/bin/env python3
"""
Fetch CBB game odds (spreads, totals, moneylines, implied team totals) for today + next 2 days
from ESPN's public mens-college-basketball scoreboard API.
Writes cbb_odds.csv.
"""

import csv
from datetime import datetime, timedelta, timezone

import requests

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo("America/New_York")
except Exception:
    EAST = timezone(timedelta(hours=-5))

SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/"
    "mens-college-basketball/scoreboard"
)
OUT_FILE = "cbb_odds.csv"


def num(val):
    try:
        v = float(val)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def parse_spread_from_details(details, home_abbr, away_abbr):
    """Parse strings like 'TXST -20.5' or 'EVEN' into (spread_home, spread_away)."""
    if not details:
        return None, None
    txt = str(details).strip()
    if txt.upper() in ("EVEN", "PK", "PICK"):
        return 0.0, 0.0
    parts = txt.split()
    if len(parts) < 2:
        return None, None
    fav = parts[0].upper()
    val = num(parts[-1])
    if val is None:
        return None, None
    if fav == home_abbr.upper():
        return val, -val
    if fav == away_abbr.upper():
        return -val, val
    return None, None


def fetch_date(date_str):
    r = requests.get(
        SCOREBOARD_URL,
        params={"dates": date_str, "groups": "50", "limit": "300"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=25,
    )
    r.raise_for_status()
    return r.json().get("events", [])


def main():
    today = datetime.now(timezone.utc).astimezone(EAST).date()
    dates = [(today + timedelta(days=i)).strftime("%Y%m%d") for i in range(3)]
    rows = []
    seen = set()

    for d in dates:
        try:
            events = fetch_date(d)
        except Exception as e:
            print(f"Odds fetch failed for {d}: {e}")
            continue
        for ev in events:
            eid = str(ev.get("id") or "")
            if not eid or eid in seen:
                continue
            comp = (ev.get("competitions") or [{}])[0]
            competitors = comp.get("competitors") or []
            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
            if not home or not away:
                continue
            home_team = (home.get("team") or {}).get("displayName") or ""
            away_team = (away.get("team") or {}).get("displayName") or ""
            home_abbr = ((home.get("team") or {}).get("abbreviation") or "").upper()
            away_abbr = ((away.get("team") or {}).get("abbreviation") or "").upper()

            odds_list = comp.get("odds") or []
            odds = odds_list[0] if odds_list else {}
            total = num(odds.get("overUnder"))
            spread_home = num(odds.get("spread"))
            spread_away = -spread_home if spread_home is not None else None
            if spread_home is None:
                spread_home, spread_away = parse_spread_from_details(
                    odds.get("details"), home_abbr, away_abbr
                )

            home_odds = odds.get("homeTeamOdds") or {}
            away_odds = odds.get("awayTeamOdds") or {}
            ml_home = home_odds.get("moneyLine", "")
            ml_away = away_odds.get("moneyLine", "")

            implied_home = ""
            implied_away = ""
            if total is not None and spread_home is not None:
                implied_home = round((total - spread_home) / 2.0, 2)
                implied_away = round((total + spread_home) / 2.0, 2)
            elif total is not None:
                implied_home = round(total / 2.0, 2)
                implied_away = round(total / 2.0, 2)

            provider = (odds.get("provider") or {}).get("name") or ""
            seen.add(eid)
            rows.append({
                "event_id": eid,
                "commence_time": ev.get("date") or "",
                "home_team": home_team,
                "away_team": away_team,
                "home_abbr": home_abbr,
                "away_abbr": away_abbr,
                "spread_home": "" if spread_home is None else round(spread_home, 2),
                "spread_away": "" if spread_away is None else round(spread_away, 2),
                "total": "" if total is None else round(total, 2),
                "implied_home": implied_home,
                "implied_away": implied_away,
                "ml_home": "" if ml_home is None else ml_home,
                "ml_away": "" if ml_away is None else ml_away,
                "provider": provider,
            })

    fields = [
        "event_id", "commence_time", "home_team", "away_team",
        "home_abbr", "away_abbr", "spread_home", "spread_away",
        "total", "implied_home", "implied_away", "ml_home", "ml_away", "provider",
    ]
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    with_totals = sum(1 for r in rows if r["total"] != "")
    print(f"Wrote {len(rows)} CBB games ({with_totals} with odds) to {OUT_FILE}")


if __name__ == "__main__":
    main()
