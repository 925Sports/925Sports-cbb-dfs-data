#!/usr/bin/env python3
"""
CBB DraftKings salary pipeline.
Fetches Classic (GameTypeId 98) and Showdown Captain Mode (GameTypeId 97) slates.
Uses public salary CSV with browser headers (avoids Apps Script 403 block).
Outputs drafttable.csv (matching 925 Sports DRAFTTABLE sheet schema) and players.csv.
"""

import csv
import re
import sys
from collections import defaultdict

import requests

LOBBY_URL = "https://www.draftkings.com/lobby/getcontests?sport=CBB"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.draftkings.com/lobby#/CBB",
    "Origin": "https://www.draftkings.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

# Confirmed from live DraftKings CBB lobby:
# 98 = Classic (3G/3F/2UTIL $50k), 97 = Showdown Captain Mode (CPT + 5 UTIL)
KEEP_GAME_TYPE_IDS = {
    98: "Classic",
    97: "Showdown Captain Mode",
}

SKIP_KEYWORDS = re.compile(
    r"best.?ball|snake|tiers|single.?stat|in.?game|stat.?only|qualifier|satellite|women|wcbb",
    re.I,
)


def fetch_lobby():
    r = requests.get(LOBBY_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def parse_game_info(game_info):
    """Parse 'MSU@GONZ 12/19/2026 05:00PM ET' into components."""
    if not game_info:
        return "", "", "", ""
    parts = game_info.strip().split()
    matchup = parts[0] if parts else ""
    date_str = ""
    time_str = ""
    for p in parts[1:]:
        if re.match(r"\d{2}/\d{2}/\d{4}", p):
            date_str = p
        elif re.match(r"\d{1,2}:\d{2}[AP]M", p, re.I):
            time_str = p
    start = f"{date_str} {time_str}".strip()
    return matchup, date_str, time_str, start


def get_opponent(team, matchup):
    if not matchup or "@" not in matchup:
        return ""
    away, home = matchup.split("@", 1)
    team = team.upper()
    if team == away.upper():
        return home.upper()
    if team == home.upper():
        return away.upper()
    return ""


def fetch_csv(dg_id):
    url = f"https://www.draftkings.com/lineup/getavailableplayerscsv?draftGroupId={dg_id}"
    r = requests.get(url, headers=HEADERS, timeout=30)
    if r.status_code != 200 or "Name" not in r.text[:300]:
        return None
    text = r.text.lstrip("\ufeff")
    reader = csv.DictReader(text.splitlines())
    rows = list(reader)
    return rows if rows else None


def fetch_available_players(dg_id):
    """Secondary endpoint that returns headshots + news status."""
    url = f"https://www.draftkings.com/lineup/getavailableplayers?draftGroupId={dg_id}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            return {}
        data = r.json()
        by_name = {}
        for p in data.get("playerList", []):
            name = f"{p.get('fn', '')} {p.get('ln', '')}".strip()
            if name:
                by_name[name] = {
                    "image": p.get("imgSm") or p.get("imgLg") or "",
                    "news": str(p.get("news", "")),
                    "injury": str(p.get("i") or ""),
                }
        return by_name
    except Exception:
        return {}


def normalize_cbb_pos(pos, roster, slate_type):
    if slate_type.startswith("Showdown"):
        return "CPT" if roster == "CPT" else "UTIL"
    tokens = [t for t in re.split(r"[^A-Z]+", (pos or "").upper()) if t]
    out = []
    for t in tokens:
        if t in ("G", "PG", "SG"):
            if "G" not in out:
                out.append("G")
        elif t in ("F", "SF", "PF", "C"):
            if "F" not in out:
                out.append("F")
    return "/".join(out) if out else (pos or "UTIL").upper()


def build_role(slate_type, start_str, game_count, matchup, suffix=""):
    """Role is the slate label shown in the optimizer dropdown."""
    date_part = ""
    time_part = ""
    m = re.search(r"(\d{2}/\d{2}/\d{4})\s+(\d{1,2}:\d{2}[AP]M)", start_str or "", re.I)
    if m:
        date_part = m.group(1)[0:5]  # MM/DD
        time_part = re.sub(r"^0(\d:)", r"\1", m.group(2))

    clean_suffix = (suffix or "").strip()
    if slate_type == "Classic":
        label = f"Classic {date_part} {time_part}, {game_count} Games".strip()
        if clean_suffix and clean_suffix.lower() not in label.lower():
            label = f"{label} {clean_suffix}"
        return label
    return f"Showdown Captain Mode {matchup} {date_part} {time_part}".strip()


def main():
    print("Fetching CBB DraftKings lobby...")
    data = fetch_lobby()
    contests = data.get("Contests", [])
    draft_groups = {dg["DraftGroupId"]: dg for dg in data.get("DraftGroups", [])}

    groups = defaultdict(lambda: {
        "contest_ids": [],
        "contest_names": [],
        "game_type_id": None,
        "slate_type": None,
        "meta": None,
    })

    for c in contests:
        gtid = c.get("gameTypeId")
        gtype_str = str(c.get("gameType") or "")
        name = c.get("n") or ""
        if SKIP_KEYWORDS.search(name):
            continue
        slate_type = KEEP_GAME_TYPE_IDS.get(gtid)
        if not slate_type:
            if gtype_str == "Classic":
                slate_type = "Classic"
            elif "Showdown" in gtype_str:
                slate_type = "Showdown Captain Mode"
            else:
                continue
        dg_id = c.get("dg")
        if not dg_id:
            continue
        g = groups[dg_id]
        g["contest_ids"].append(str(c.get("id", "")))
        g["contest_names"].append(name)
        g["game_type_id"] = gtid
        g["slate_type"] = slate_type
        if dg_id in draft_groups:
            g["meta"] = draft_groups[dg_id]

    if not groups:
        print("No CBB Classic or Showdown Captain Mode contests currently in lobby (off-slate).")
        sys.exit(0)

    all_drafttable = []
    all_players = []
    total_players = 0

    for dg_id, info in sorted(groups.items()):
        meta = info["meta"] or {}
        slate_type = info["slate_type"]
        game_count = meta.get("GameCount", 1)
        suffix = meta.get("ContestStartTimeSuffix") or ""
        print(f"Fetching CSV for dg={dg_id} ({slate_type}, {game_count} games)...")

        rows = fetch_csv(dg_id)
        if not rows:
            print(f"  CSV returned 0 player rows for {dg_id}. Skipping.")
            continue

        extra = fetch_available_players(dg_id)

        # Find earliest game start time in this slate for clean Classic label
        sample_game = rows[0].get("Game Info", "")
        matchup, date_str, time_str, start_raw = parse_game_info(sample_game)
        role = build_role(slate_type, start_raw, game_count, matchup, suffix)

        contest_ids_short = ";".join(info["contest_ids"][:20])
        contest_ids_full = ";".join(info["contest_ids"])
        contest_names_short = ";".join(info["contest_names"][:10])

        for row in rows:
            name = (row.get("Name") or "").strip()
            if not name:
                continue
            salary = int(float(row.get("Salary") or 0))
            if salary <= 0:
                continue
            draftable_id = str(row.get("ID") or "").strip()
            position = (row.get("Position") or "").upper()
            roster = (row.get("Roster Position") or "").upper()
            team = (row.get("TeamAbbrev") or "").upper()
            game_info = row.get("Game Info", "")
            status = (row.get("Status") or "").strip()
            extra_info = extra.get(name, {})
            image = extra_info.get("image", "")
            news_status = extra_info.get("news", "")
            injury_desc = extra_info.get("injury", "")

            matchup_p, date_p, _, start_p = parse_game_info(game_info)
            opponent = get_opponent(team, matchup_p)
            game = matchup_p.replace("@", " @ ") if matchup_p else ""
            start_time = start_p
            player_id = f"{name}|{team}"

            name_parts = name.split()
            first = name_parts[0] if name_parts else ""
            last = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""
            pos_out = normalize_cbb_pos(position, roster, slate_type)
            player_name_slate = f"{name} - {slate_type}"

            draft_row = [
                player_name_slate,
                contest_ids_short,
                player_id,
                draftable_id,
                name,
                first,
                last,
                salary,
                pos_out,
                team,
                game,
                start_time,
                image,
                game,
                slate_type,
                "CBB",
                (date_p or date_str)[:5],
                role,
                contest_names_short,
                contest_ids_full,
                role,
                status,
                news_status,
                injury_desc,
            ]
            all_drafttable.append(draft_row)

            player_row = [
                name,
                pos_out,
                team,
                opponent,
                role,
                slate_type,
                salary,
                draftable_id,
                game,
                start_time,
                image,
            ]
            all_players.append(player_row)
            total_players += 1

        print(f"  Added {len(rows)} rows for {role}")

    if total_players == 0:
        print("WARNING: No player rows collected from any CSV. Not overwriting existing files.")
        sys.exit(1)

    draft_headers = [
        "Player Name - Slate Type", "Contest IDs", "Player ID", "Draftable ID",
        "Player Name", "First Name", "Last Name", "Salary", "Position", "Team",
        "Game", "Game Start Time", "Player Image", "Tournament", "Slate Type",
        "Game Type", "Date", "Role", "Contest Names", "Contest IDs (Full)", "Slate Header",
        "Status", "News Status", "Injury Description",
    ]
    with open("drafttable.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(draft_headers)
        w.writerows(all_drafttable)
    print(f"Wrote {len(all_drafttable)} rows to drafttable.csv")

    player_headers = [
        "Player Name", "Position", "Team", "Opponent", "Slate", "Slate Type",
        "Salary", "Draftable ID", "Game", "Game Start Time", "Player Image",
    ]
    with open("players.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(player_headers)
        w.writerows(all_players)
    print(f"Wrote {len(all_players)} rows to players.csv")


if __name__ == "__main__":
    main()
