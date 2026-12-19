#!/usr/bin/env python3
"""
Fetch CBB schedule for recent + upcoming days (for back-to-back flags in index.html).
Writes cbb_schedule.json matching nba_schedule.json schema.
"""

import json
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
OUT_FILE = "cbb_schedule.json"


def main():
    today = datetime.now(timezone.utc).astimezone(EAST).date()
    days = {}
    for offset in range(-3, 4):
        d = today + timedelta(days=offset)
        ds = d.strftime("%Y%m%d")
        iso = d.isoformat()
        teams = set()
        try:
            r = requests.get(
                SCOREBOARD_URL,
                params={"dates": ds, "groups": "50", "limit": "300"},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=25,
            )
            r.raise_for_status()
            for ev in r.json().get("events", []):
                comp = (ev.get("competitions") or [{}])[0]
                for c in comp.get("competitors") or []:
                    abbr = ((c.get("team") or {}).get("abbreviation") or "").upper()
                    if abbr:
                        teams.add(abbr)
        except Exception as e:
            print(f"Schedule fetch error for {iso}: {e}")
        days[iso] = sorted(teams)

    out = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "days": days,
    }
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    print(f"Wrote schedule for {len(days)} days to {OUT_FILE}")


if __name__ == "__main__":
    main()
