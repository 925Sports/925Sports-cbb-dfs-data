#!/usr/bin/env python3
"""
Shared CBB helpers: player-name keys and team-abbreviation matching.

Team codes are normalised to the ESPN abbreviation (the codes used in cbb_odds.csv,
cbb_game_log.csv, cbb_dvp.csv and cbb_schedule.json). DraftKings uses its own codes for
some schools (STJN, DPU, CINCY, CRE, VU, NCST, MST, SD, IL, MIZZ, UCONN, UH, UW ...), and
the projection sheets use full school names ("MISSISSIPPI STATE BULLDOGS").

DK codes are resolved per slate:
  1. Known DK -> ESPN aliases, accepted only if that ESPN team plays on the game date.
  2. The DK code itself, if that ESPN team plays on the game date.
  3. Game matching: the DK game (both teams + date) is matched to the ESPN game.
Anything unresolved falls back to the alias table, then the code itself.
"""

import csv
import json
import os
import re
import unicodedata
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    EAST = timezone(timedelta(hours=-5))

SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\b")

ESPN_TEAMS_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/"
    "mens-college-basketball/teams?limit=500&groups=50"
)
ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/"
    "mens-college-basketball/scoreboard"
)
TEAM_MAP_FILE = "cbb_team_map.json"

# DraftKings abbreviation -> ESPN abbreviation (only codes that differ).
DK_TO_ESPN = {
    "STJN": "SJU", "STJ": "SJU", "STJOHNS": "SJU",
    "DPU": "DEP", "DEPAUL": "DEP",
    "CINCY": "CIN", "UC": "CIN",
    "CRE": "CREI", "CREIGH": "CREI",
    "VU": "VILL", "NOVA": "VILL",
    "NCST": "NCSU", "NCSTATE": "NCSU",
    "MST": "MRST",
    "SD": "USD",
    "IL": "ILL",
    "MIZZ": "MIZ", "MIZZOU": "MIZ",
    "UCONN": "CONN",
    "UH": "HOU",
    "UW": "WASH",
    "MISSST": "MSST", "MSST": "MSST",
    "GONZ": "GONZ", "ZAGA": "GONZ",
    "UVA": "UVA", "VA": "UVA",
    "WISC": "WIS",
    "MICH": "MICH",
    "UK": "UK",
    "KU": "KU",
}


def norm_key(name):
    text = str(name or "").lower()
    text = re.sub(r"[.'\u2019]", "", text).replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def base_key(name):
    """Suffix/accent free key, spaces kept ('jeremy fears')."""
    text = unicodedata.normalize("NFD", norm_key(name))
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = SUFFIX.sub(" ", text)
    text = re.sub(r"[^a-z ]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def tight_key(name):
    """Letters only, suffix free ('jacobbgillespie' == 'Jacobb Gillespie')."""
    return base_key(name).replace(" ", "")


def loose_key(name):
    """First initial + last name ('j gillespie')."""
    parts = base_key(name).split()
    if len(parts) < 2:
        return ""
    return parts[0][0] + " " + parts[-1]


def num(val, default=0.0):
    if val is None or val == "":
        return default
    try:
        out = float(str(val).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return default
    return out if out == out else default


def _get_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def norm_school(s):
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("st.", "state").replace("'", "").replace(".", "").replace("-", " ")
    s = s.replace("(", " ").replace(")", " ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = re.sub(r"\bst\b", "state", s)
    return re.sub(r"\s+", " ", s).strip()


SCHOOL_MANUAL = {
    "connecticut": "CONN", "uconn": "CONN", "mississippi": "MISS", "ole miss": "MISS",
    "north carolina state": "NCSU", "nc state": "NCSU", "louisiana state": "LSU",
    "central florida": "UCF", "miami": "MIA", "miami oh": "M-OH", "miami ohio": "M-OH",
    "southern california": "USC", "louisiana": "UL", "louisiana lafayette": "UL",
    "arkansas little rock": "LR", "little rock": "LR", "arkansas pine bluff": "UAPB",
    "um kansas city": "KC", "kansas city": "KC", "e tennessee state": "ETSU",
    "east tennessee state": "ETSU", "fairleigh dickinson": "FDU", "se louisiana": "SELA",
    "texas a and m commerce": "ETAM", "east texas a and m": "ETAM", "loyola md": "L-MD",
    "loyola maryland": "L-MD", "wisconsin milwaukee": "MILW", "texas a and m cc": "AMCC",
    "texas a and m corpus christi": "AMCC", "virginia": "UVA", "st johns": "SJU",
    "saint johns": "SJU", "new orleans": "NOLA", "st peters": "SPU", "saint peters": "SPU",
    "usc upstate": "UPST", "sam houston state": "SHSU", "sam houston": "SHSU",
}
KEEP_TAIL = {
    "upstate", "state", "tech", "christian", "southern", "northern", "eastern", "western",
    "central", "international", "atlantic", "baptist", "oh", "ohio", "cc", "commerce",
}


class TeamResolver:
    def __init__(self):
        self.espn_teams = {}
        self.games_by_date = defaultdict(list)  # 'YYYY-MM-DD' -> [(away, home)]
        self.teams_by_date = defaultdict(set)
        self.dk_map = {}  # (date, DK code) -> ESPN code
        self.dk_global = {}  # DK code -> ESPN code (only when unambiguous)
        self.school_idx = {}
        self._load_espn_teams()
        self._load_scoreboards()
        self._load_local_files()
        self._build_school_index()

    # ------------------------------------------------------------ loading
    def _add_team(self, t):
        ab = str(t.get("abbreviation") or "").upper()
        if not ab:
            return
        self.espn_teams.setdefault(ab, {
            "loc": t.get("location") or "",
            "disp": t.get("displayName") or "",
            "short": t.get("shortDisplayName") or "",
            "name": t.get("name") or "",
        })

    def _load_espn_teams(self):
        try:
            j = _get_json(ESPN_TEAMS_URL)
            for s in j["sports"][0]["leagues"][0]["teams"]:
                self._add_team(s["team"])
        except Exception as e:
            print("Team list fetch failed:", e)

    def _load_scoreboards(self):
        today = datetime.now(timezone.utc).astimezone(EAST).date()
        for off in range(-2, 4):
            d = today + timedelta(days=off)
            try:
                j = _get_json(ESPN_SCOREBOARD_URL + "?dates=%s&groups=50&limit=400" % d.strftime("%Y%m%d"))
            except Exception as e:
                print("Scoreboard fetch failed for", d, e)
                continue
            for ev in j.get("events", []):
                comp = (ev.get("competitions") or [{}])[0]
                comps = comp.get("competitors") or []
                if len(comps) != 2:
                    continue
                home = next((c for c in comps if c.get("homeAway") == "home"), comps[0])
                away = next((c for c in comps if c.get("homeAway") == "away"), comps[1])
                for c in comps:
                    self._add_team(c.get("team") or {})
                ha = str((home.get("team") or {}).get("abbreviation") or "").upper()
                aa = str((away.get("team") or {}).get("abbreviation") or "").upper()
                # ESPN dates are UTC; group by US/Eastern date as well as UTC date.
                dates = {d.isoformat()}
                try:
                    utc = datetime.fromisoformat(str(ev.get("date")).replace("Z", "+00:00"))
                    dates.add(utc.astimezone(EAST).date().isoformat())
                except Exception:
                    pass
                for ds in dates:
                    self.games_by_date[ds].append((aa, ha))
                    self.teams_by_date[ds].update([aa, ha])

    def _load_local_files(self):
        if os.path.exists("cbb_odds.csv"):
            with open("cbb_odds.csv", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    ha = (r.get("home_abbr") or "").upper()
                    aa = (r.get("away_abbr") or "").upper()
                    ds = ""
                    try:
                        utc = datetime.fromisoformat(str(r.get("commence_time")).replace("Z", "+00:00"))
                        ds = utc.astimezone(EAST).date().isoformat()
                    except Exception:
                        pass
                    if ha and aa and ds:
                        if (aa, ha) not in self.games_by_date[ds]:
                            self.games_by_date[ds].append((aa, ha))
                        self.teams_by_date[ds].update([aa, ha])
                    for ab, nm in ((ha, r.get("home_team")), (aa, r.get("away_team"))):
                        if ab and ab not in self.espn_teams:
                            self.espn_teams[ab] = {"loc": "", "disp": nm or "", "short": "", "name": ""}

    def _build_school_index(self):
        for ab, t in self.espn_teams.items():
            for k in ("loc", "disp", "short"):
                if t.get(k):
                    self.school_idx.setdefault(norm_school(t[k]), ab)

    # ------------------------------------------------------------ schools
    def school_to_espn(self, name):
        n = norm_school(name)
        if not n:
            return ""
        if n in SCHOOL_MANUAL:
            return SCHOOL_MANUAL[n]
        if n in self.school_idx:
            return self.school_idx[n]
        w = n.split()
        while len(w) > 1:
            if w[-1] in KEEP_TAIL:
                return ""
            w = w[:-1]
            cand = " ".join(w)
            if cand in SCHOOL_MANUAL:
                return SCHOOL_MANUAL[cand]
            if cand in self.school_idx:
                return self.school_idx[cand]
        return ""

    # ------------------------------------------------------------ DK codes
    def _candidates(self, dk):
        dk = (dk or "").upper().strip()
        out = []
        if dk in DK_TO_ESPN:
            out.append(DK_TO_ESPN[dk])
        if dk not in out:
            out.append(dk)
        return out

    def resolve_dk_game(self, date_iso, away_dk, home_dk):
        games = self.games_by_date.get(date_iso) or []
        on_date = self.teams_by_date.get(date_iso) or set()
        res = {}
        for code in (away_dk, home_dk):
            for cand in self._candidates(code):
                if cand in on_date:
                    res[code] = cand
                    break
        if len(res) < 2 and games:
            # Use the resolved side to find the ESPN game and take the opponent.
            for code, other in ((away_dk, home_dk), (home_dk, away_dk)):
                if code in res and other not in res:
                    known = res[code]
                    opps = set()
                    for a, h in games:
                        if a == known:
                            opps.add(h)
                        elif h == known:
                            opps.add(a)
                    if len(opps) == 1:
                        res[other] = opps.pop()
        for code in (away_dk, home_dk):
            if code and code not in res:
                cands = self._candidates(code)
                res[code] = cands[0]
        for code, espn in res.items():
            if code:
                self.dk_map[(date_iso, code)] = espn
        return res

    def dk_to_espn(self, dk, date_iso=None):
        dk = (dk or "").upper().strip()
        if not dk:
            return ""
        if date_iso and (date_iso, dk) in self.dk_map:
            return self.dk_map[(date_iso, dk)]
        if dk in self.dk_global:
            return self.dk_global[dk]
        return self._candidates(dk)[0]

    def learn_from_drafttable(self, rows):
        """rows: drafttable dict rows. Resolves every DK team using its game + date."""
        seen = set()
        for r in rows:
            game = (r.get("Game") or "").strip()
            if "@" not in game:
                continue
            away, home = [x.strip().upper() for x in game.split("@", 1)]
            ds = dk_date_iso(r.get("Game Start Time") or "")
            key = (ds, away, home)
            if key in seen:
                continue
            seen.add(key)
            self.resolve_dk_game(ds, away, home)
        by_code = defaultdict(set)
        for (ds, code), espn in self.dk_map.items():
            by_code[code].add(espn)
        self.dk_global = {c: next(iter(v)) for c, v in by_code.items() if len(v) == 1}
        return self.dk_map

    def save(self, path=TEAM_MAP_FILE):
        espn_to_dk = {}
        for code, espn in self.dk_global.items():
            if code != espn:
                espn_to_dk[espn] = code
        out = {
            "updated": datetime.now(timezone.utc).isoformat(),
            "note": "dk_to_espn maps DraftKings team codes to the ESPN codes used in odds, game logs and DVP.",
            "dk_to_espn": dict(sorted(self.dk_global.items())),
            "espn_to_dk": dict(sorted(espn_to_dk.items())),
            "by_date": {"%s|%s" % k: v for k, v in sorted(self.dk_map.items())},
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
        return out


def dk_date_iso(start):
    """'12/19/2026 05:00PM' -> '2026-12-19'."""
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(start or ""))
    if not m:
        return ""
    return "%s-%02d-%02d" % (m.group(3), int(m.group(1)), int(m.group(2)))


def opp_from_game(team, game):
    if "@" not in (game or ""):
        return ""
    a, h = [x.strip().upper() for x in game.split("@", 1)]
    t = (team or "").upper()
    return h if t == a else (a if t == h else "")
