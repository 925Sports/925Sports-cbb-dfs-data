#!/usr/bin/env python3
"""
Fetch and build cbb_injuries.csv for CBB DFS.

Combines three zero-key, GitHub-Actions-safe sources:
  1. Covers.com public NCAAB injury report (180+ D-I rows with full player names, statuses, notes).
  2. DraftKings drafttable.csv live Status column (captures mid-major OUT/Q flags on active slates).
  3. Game-log inferred availability (rotation players with >=3 GP and >=10 min/g who missed their
     team's last >=2 consecutive games in cbb_game_log.csv), flagged separately as LIKELY OUT.

Fails soft (exit 0) if the network fetch fails so cbb-dfs.yml never breaks.
"""

import csv
import html as html_lib
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

import requests

from cbb_common import TeamResolver, base_key, num, dk_date_iso

OUT_FILE = "cbb_injuries.csv"
COVERS_URL = "https://www.covers.com/sport/basketball/ncaab/injuries"
HTTP_H = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}
HEADERS = ["player", "team", "status", "injury", "note", "updated", "source"]

STATUS_RANK = {"OUT": 5, "DOUBTFUL": 4, "QUESTIONABLE": 3, "GTD": 3, "PROBABLE": 2, "LIKELY OUT": 1}


def norm_status(raw):
    s = (raw or "").strip().upper()
    if not s:
        return ""
    if s in ("O", "OUT", "IR", "IL", "INJ", "SUSP", "SUSPENDED") or s.startswith("OUT"):
        return "OUT"
    if s in ("D", "DOUBTFUL") or s.startswith("DOUBT"):
        return "DOUBTFUL"
    if s in ("Q", "QUES", "QUESTIONABLE") or s.startswith("QUEST"):
        return "QUESTIONABLE"
    if "GTD" in s or "GAME TIME" in s or "GAME-TIME" in s:
        return "GTD"
    if s in ("P", "PROB", "PROBABLE") or s.startswith("PROB"):
        return "PROBABLE"
    if "LIKELY OUT" in s:
        return "LIKELY OUT"
    return s


def load_cached_covers():
    if not os.path.exists(OUT_FILE):
        return []
    out = []
    try:
        with open(OUT_FILE, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if "covers" in (r.get("source") or "").lower():
                    out.append({k: r.get(k, "") for k in HEADERS})
    except Exception:
        return []
    return out


def fetch_covers_injuries(tr):
    text = ""
    for attempt in (1, 2):
        try:
            r = requests.get(COVERS_URL, headers=HTTP_H, timeout=45)
            r.raise_for_status()
            text = r.text
            break
        except Exception as e:
            print("Covers CBB injury fetch attempt %d failed: %s" % (attempt, e))
    if not text:
        cached = load_cached_covers()
        if cached:
            print("Preserving %d cached Covers injury rows" % len(cached))
        return cached

    rows = []
    sections = re.split(r"<section>", text)[1:]
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for sec in sections:
        m_name = re.search(r"covers-CoversMatchups-teamName.*?<a[^>]*>(.*?)</a>", sec, re.S)
        if not m_name:
            continue
        raw_team = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", m_name.group(1)))).strip()
        m_code = re.search(r"injuryCollapse([A-Za-z0-9]+)", sec)
        cov_code = m_code.group(1).upper() if m_code else ""
        espn_team = tr.school_to_espn(raw_team) or cov_code
        if not espn_team:
            continue
        tbodies = re.findall(r"<tbody>(.*?)</tbody>", sec, re.S)
        if len(tbodies) < 2:
            continue
        trs = re.findall(r"<tr[^>]*>(.*?)</tr>", tbodies[1], re.S)
        i = 0
        while i < len(trs):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", trs[i], re.S)
            if len(tds) >= 3:
                m_href = re.search(r"/players/\d+/([a-z0-9-]+)", tds[0])
                if m_href:
                    pname = " ".join(w.capitalize() for w in m_href.group(1).split("-") if w)
                else:
                    pname = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", tds[0]))).strip()
                st_raw = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", tds[2]))).strip()
                date_m = re.search(r"\(([^)]+)\)", st_raw)
                upd = date_m.group(1).strip() if date_m else now_iso
                st_clean = re.sub(r"\([^)]*\)", "", st_raw).strip()
                parts = [p.strip() for p in st_clean.split(" - ", 1)]
                status = norm_status(parts[0])
                injury = parts[1] if len(parts) > 1 else ""
                note = ""
                if i + 1 < len(trs):
                    ntds = re.findall(r"<td[^>]*>(.*?)</td>", trs[i + 1], re.S)
                    if len(ntds) == 1:
                        note = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", ntds[0]))).strip()
                        i += 1
                if pname and status:
                    rows.append({
                        "player": pname, "team": espn_team, "status": status,
                        "injury": injury, "note": note, "updated": upd, "source": "covers",
                    })
            i += 1
    print("Covers CBB injuries: %d rows across %d teams" % (len(rows), len({r["team"] for r in rows})))
    return rows


def infer_dk_to_espn_from_logs(dt):
    """Map DK team codes to ESPN game-log team codes via player name voting (handles small-slate MVC/mid-majors)."""
    if not os.path.exists("cbb_game_log.csv"):
        return {}
    player_teams = defaultdict(Counter)
    with open("cbb_game_log.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            t = (r.get("TEAM") or "").upper()
            bk = base_key(r.get("PLAYER"))
            if t and bk:
                player_teams[bk][t] += 1
    votes = defaultdict(Counter)
    for r in dt:
        tdk = (r.get("Team") or "").upper()
        bk = base_key(r.get("Player Name"))
        if tdk and bk in player_teams:
            top_t = player_teams[bk].most_common(1)[0][0]
            votes[tdk][top_t] += 1
    return {tdk: c.most_common(1)[0][0] for tdk, c in votes.items() if c}


def load_dk_injuries(tr):
    rows = []
    if not os.path.exists("drafttable.csv"):
        return rows, set()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open("drafttable.csv", encoding="utf-8") as f:
        dt = list(csv.DictReader(f))
    tr.learn_from_drafttable(dt)
    log_map = infer_dk_to_espn_from_logs(dt)
    slate_teams = set()
    seen = set()
    for r in dt:
        name = (r.get("Player Name") or "").strip()
        team_dk = (r.get("Team") or "").upper()
        ds = dk_date_iso(r.get("Game Start Time") or "")
        espn_team = log_map.get(team_dk) or tr.dk_to_espn(team_dk, ds)
        if espn_team:
            slate_teams.add(espn_team)
        st = norm_status(r.get("Status") or "")
        if not name or not st:
            continue
        key = (espn_team, base_key(name))
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "player": name, "team": espn_team, "status": st,
            "injury": "Slate status", "note": f"Listed {st} on DraftKings slate",
            "updated": now_iso, "source": "draftkings",
        })
    print("DraftKings slate injuries: %d players across %d slate teams (%s)" % (len(rows), len(slate_teams), sorted(slate_teams)))
    return rows, slate_teams


def parse_log_date_iso(d):
    s = (d or "").strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        return "%s-%02d-%02d" % (m.group(3), int(m.group(1)), int(m.group(2)))
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    return ""


def infer_game_log_absences(slate_teams, min_gp=3, min_avg_min=10.0, min_missed=2):
    """Flag rotation players who missed their team's last >= min_missed consecutive games."""
    rows = []
    if not os.path.exists("cbb_game_log.csv") or not slate_teams:
        return rows
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    team_dates = defaultdict(set)
    player_games = defaultdict(list)
    with open("cbb_game_log.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            team = (r.get("TEAM") or "").upper()
            if team not in slate_teams:
                continue
            ds = parse_log_date_iso(r.get("GAME DATE"))
            mn = num(r.get("MIN"))
            if not ds or mn <= 0:
                continue
            team_dates[team].add(ds)
            pname = (r.get("PLAYER") or "").strip()
            if pname:
                player_games[(team, base_key(pname))].append((ds, mn, pname))

    for (team, bk), gs in player_games.items():
        if len(gs) < min_gp:
            continue
        avg_m = sum(m for _, m, _ in gs) / len(gs)
        if avg_m < min_avg_min:
            continue
        tdates = sorted(team_dates[team], reverse=True)
        pg_set = {d for d, _, _ in gs}
        missed = 0
        for d in tdates:
            if d in pg_set:
                break
            missed += 1
        if missed >= min_missed:
            last_d = max(pg_set)
            pname = sorted(gs, key=lambda x: x[0], reverse=True)[0][2]
            rows.append({
                "player": pname, "team": team, "status": "LIKELY OUT",
                "injury": f"Missed last {missed} team games",
                "note": f"Inferred from game logs: averaged {avg_m:.1f} min in {len(gs)} GP, last played {last_d} (missed {missed} straight)",
                "updated": now_iso, "source": "game_log_inferred",
            })
    print("Game-log inferred absences (slate teams, missed>=%d): %d players" % (min_missed, len(rows)))
    return rows


def main():
    tr = TeamResolver()
    dk_rows, slate_teams = load_dk_injuries(tr)
    cov_rows = fetch_covers_injuries(tr)
    inf_rows = infer_game_log_absences(slate_teams)

    merged = {}
    for r in cov_rows + dk_rows + inf_rows:
        key = (r["team"].upper(), base_key(r["player"]))
        prev = merged.get(key)
        if prev is None:
            merged[key] = r
            continue
        r_rank = STATUS_RANK.get(r["status"], 0)
        p_rank = STATUS_RANK.get(prev["status"], 0)
        if prev["source"] == "game_log_inferred" and r["source"] != "game_log_inferred":
            merged[key] = r
        elif r["source"] == "game_log_inferred":
            continue
        elif r_rank > p_rank:
            if not r["note"] or r["source"] == "draftkings":
                r["note"] = prev["note"] or r["note"]
                r["injury"] = prev["injury"] or r["injury"]
            r["source"] = prev["source"] + "+" + r["source"]
            merged[key] = r
        else:
            if r["source"] not in prev["source"]:
                prev["source"] = prev["source"] + "+" + r["source"]

    out = sorted(merged.values(), key=lambda x: (x["team"], -STATUS_RANK.get(x["status"], 0), x["player"]))
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HEADERS)
        w.writeheader()
        w.writerows(out)
    slate_out = [r for r in out if r["team"] in slate_teams]
    print("Wrote %d total rows to %s (%d on current slate)" % (len(out), OUT_FILE, len(slate_out)))
    for r in slate_out:
        print("  [SLATE]", r["team"], r["player"], "|", r["status"], "|", r["injury"], "|", r["source"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
