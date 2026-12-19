#!/usr/bin/env python3
"""
FanDuel CBB projections fetcher (graceful fallback if FanDuel Research has no active CBB slate).
Writes fanduel_cbb_projections.json matching the schema expected by index.html.
"""

import json
import re
from datetime import datetime, timezone

import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://www.fanduel.com",
    "Referer": "https://www.fanduel.com/research/ncaab/fantasy/dfs-projections",
}

GRAPHQL_URL = "https://fdresearch-api.fanduel.com/graphql"

QUERY = """
query GetProjections($input: ProjectionsInput!) {
  getProjections(input: $input) {
    ... on NcaabPlayer {
      player {
        name
        position
        numberFireId
      }
      team { abbreviation }
      minutes
      fantasy
      points
      rebounds
      assists
      steals
      blocks
      turnovers
      salary
      value
    }
  }
}
"""


def clean_number(val):
    if val is None or val == "" or str(val).upper() == "N/A":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = str(val).replace("$", "").replace(",", "").strip()
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        return 0.0


def find_candidate_ids():
    for url in (
        "https://www.fanduel.com/research/ncaab/fantasy/dfs-projections",
        "https://www.fanduel.com/research/cbb/fantasy/dfs-projections",
    ):
        try:
            r = requests.get(url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=15)
            if r.status_code != 200:
                continue
            candidates = sorted(set(re.findall(r"\b(1[0-3]\d{5,6})\b", r.text)), reverse=True)
            if candidates:
                print(f"Found {len(candidates)} candidate FD CBB slate IDs from {url}")
                return candidates[:10]
        except Exception as e:
            print(f"FD scrape error ({url}): {e}")
    return []


def test_slate(slate_id):
    payload = {
        "query": QUERY,
        "variables": {
            "input": {
                "sport": "NCAAB",
                "slateId": str(slate_id),
                "platform": "FD",
            }
        },
    }
    try:
        r = requests.post(GRAPHQL_URL, json=payload, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return None
        data = r.json()
        if "errors" in data:
            return None
        rows = (data.get("data") or {}).get("getProjections") or []
        return rows if rows else None
    except Exception:
        return None


def main():
    players = []
    used_slate = ""
    for sid in find_candidate_ids():
        rows = test_slate(sid)
        if rows:
            used_slate = str(sid)
            for row in rows:
                pl = row.get("player") or {}
                name = (pl.get("name") or "").strip()
                if not name:
                    continue
                players.append({
                    "name": name,
                    "position": (pl.get("position") or "").upper(),
                    "team": ((row.get("team") or {}).get("abbreviation") or "").upper(),
                    "salary": int(clean_number(row.get("salary"))),
                    "fantasy": round(clean_number(row.get("fantasy")), 2),
                    "minutes": round(clean_number(row.get("minutes")), 2),
                    "points": round(clean_number(row.get("points")), 2),
                    "rebounds": round(clean_number(row.get("rebounds")), 2),
                    "assists": round(clean_number(row.get("assists")), 2),
                    "steals": round(clean_number(row.get("steals")), 2),
                    "blocks": round(clean_number(row.get("blocks")), 2),
                    "turnovers": round(clean_number(row.get("turnovers")), 2),
                    "value": round(clean_number(row.get("value")), 2),
                })
            break

    out = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "slate_id": used_slate,
        "count": len(players),
        "players": players,
    }
    with open("fanduel_cbb_projections.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    print(f"Wrote {len(players)} players to fanduel_cbb_projections.json (slate={used_slate or 'none'})")


if __name__ == "__main__":
    main()
