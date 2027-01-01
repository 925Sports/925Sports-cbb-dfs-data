#!/usr/bin/env python3
"""
Fetch current college basketball player prop lines into cbb_props.csv.

Sources, both public and unauthenticated:
  - PrizePicks partner projections for league CBB (standard lines only;
    demon/goblin lines are shaded alternates and are skipped).
  - FanDuel Sportsbook public event pages, player points/rebounds/assists/combos.

Fail-soft: if both sources fail, the previous cbb_props.csv is left in place.
"""

import csv
import json
import os
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from cbb_common import TeamResolver, base_key

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo('America/New_York')
except Exception:
    EAST = timezone(timedelta(hours=-5))

OUT = 'cbb_props.csv'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'
FIELDS = ['date', 'player', 'team', 'market', 'line', 'source', 'updated']

PP_MARKETS = {
    'Points': 'points',
    'Rebounds': 'reb',
    'Assists': 'ast',
    '3-PT Made': '3pm',
    'Pts+Rebs+Asts': 'pra',
    'Fantasy Score': 'fantasy',
    'Pts+Rebs': 'pr',
    'Pts+Asts': 'pa',
    'Rebs+Asts': 'ra',
    'Steals': 'stl',
    'Blocked Shots': 'blk',
    'Turnovers': 'tov',
}
FD_MARKETS = {
    'PLAYER_TOTAL_POINTS': 'points',
    'PLAYER_TOTAL_REBOUNDS': 'reb',
    'PLAYER_TOTAL_ASSISTS': 'ast',
    'PLAYER_TOTAL_MADE_3_POINT_FIELD_GOALS': '3pm',
    'PLAYER_TOTAL_THREES': '3pm',
    'PLAYER_TOTAL_POINTS_+_REBOUNDS_+_ASSISTS': 'pra',
    'PLAYER_TOTAL_POINTS_+_REBOUNDS': 'pr',
    'PLAYER_TOTAL_POINTS_+_ASSISTS': 'pa',
    'PLAYER_TOTAL_REBOUNDS_+_ASSISTS': 'ra',
}


def get_json(url, timeout=40):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def et_date(iso):
    s = str(iso or '')
    if not s:
        return ''
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(EAST).date().isoformat()
    except Exception:
        return s[:10]


def slate_dates():
    dates = set()
    if not os.path.exists('drafttable.csv'):
        return dates
    with open('drafttable.csv', encoding='utf-8') as f:
        for r in csv.DictReader(f):
            m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', r.get('Game Start Time') or '')
            if m:
                dates.add('%s-%02d-%02d' % (m.group(3), int(m.group(1)), int(m.group(2))))
    return dates


PROP_TEAM_ALIASES = {
    'IND': 'IU',
    'OKLA': 'OU',
    'SCAR': 'SC',
}


def espn_team(tr, code):
    code = (code or '').strip().upper()
    if not code:
        return ''
    if code in PROP_TEAM_ALIASES:
        return PROP_TEAM_ALIASES[code]
    mapped = tr.dk_to_espn(code)
    if mapped:
        return str(mapped).upper()
    school = tr.school_to_espn(code)
    return str(school or code).upper()


def fetch_prizepicks(tr, dates, updated):
    url = 'https://partner-api.prizepicks.com/projections?league_id=20&per_page=1000'
    data = get_json(url)
    players = {}
    for inc in data.get('included') or []:
        if inc.get('type') == 'new_player':
            players[inc.get('id')] = inc.get('attributes') or {}
    rows = []
    skipped_alt = 0
    for p in data.get('data') or []:
        a = p.get('attributes') or {}
        if a.get('odds_type') != 'standard':
            skipped_alt += 1
            continue
        if a.get('status') not in (None, '', 'pre_game'):
            continue
        market = PP_MARKETS.get(a.get('stat_type') or '')
        if not market:
            continue
        try:
            line = float(a.get('line_score'))
        except (TypeError, ValueError):
            continue
        if line <= 0:
            continue
        ds = et_date(a.get('start_time'))
        if dates and ds and ds not in dates:
            continue
        rel = ((p.get('relationships') or {}).get('new_player') or {}).get('data') or {}
        pl = players.get(rel.get('id')) or {}
        if pl.get('combo'):
            continue
        name = (pl.get('name') or pl.get('display_name') or '').strip()
        if not name:
            continue
        rows.append({
            'date': ds,
            'player': name,
            'team': espn_team(tr, pl.get('team')),
            'market': market,
            'line': line,
            'source': 'prizepicks',
            'updated': updated,
        })
    print('PrizePicks standard prop rows kept: %d (alternate lines skipped: %d)' % (len(rows), skipped_alt))
    return rows


def fetch_fanduel(tr, dates, updated):
    page = get_json(
        'https://sbapi.il.sportsbook.fanduel.com/api/content-managed-page'
        '?page=CUSTOM&customPageId=ncaab&pbHorizontal=false&_ak=FhMFpcPWXMeyZxOx&timezone=America%2FNew_York'
    )
    events = ((page.get('attachments') or {}).get('events') or {})
    games = []
    for e in events.values():
        name = e.get('name') or ''
        if '@' not in name:
            continue
        ds = et_date(e.get('openDate'))
        if dates and ds and ds not in dates:
            continue
        games.append((e.get('eventId'), name, ds))
    tabs = ['player-points', 'player-rebounds', 'player-assists', 'player-combos']
    rows = []
    seen = set()
    for eid, gname, ds in games:
        for tab in tabs:
            try:
                d = get_json(
                    'https://sbapi.il.sportsbook.fanduel.com/api/event-page'
                    '?_ak=FhMFpcPWXMeyZxOx&eventId=%s&tab=%s' % (eid, tab)
                )
            except Exception as ex:
                print('FanDuel event %s tab %s failed: %s' % (eid, tab, ex))
                continue
            markets = ((d.get('attachments') or {}).get('markets') or {})
            for m in markets.values():
                market = FD_MARKETS.get(m.get('marketType') or '')
                if not market:
                    continue
                player = ''
                team = ''
                line = None
                for rn in m.get('runners') or []:
                    nm = rn.get('runnerName') or ''
                    if ' Over' in nm:
                        player = nm.rsplit(' Over', 1)[0].strip()
                    h = rn.get('handicap')
                    try:
                        hv = float(h)
                    except (TypeError, ValueError):
                        hv = 0.0
                    if hv > 0:
                        line = hv
                if not player or not line:
                    continue
                tm = re.search(r'\(([^)]+)\)\s*$', player)
                if tm:
                    team = tm.group(1).strip()
                    player = player[:tm.start()].strip()
                key = (ds, base_key(player), market, round(line, 2))
                if key in seen:
                    continue
                seen.add(key)
                rows.append({
                    'date': ds,
                    'player': player,
                    'team': espn_team(tr, team),
                    'market': market,
                    'line': line,
                    'source': 'fanduel_sportsbook',
                    'updated': updated,
                })
    print('FanDuel sportsbook prop rows kept: %d from %d games' % (len(rows), len(games)))
    return rows


def main():
    updated = datetime.now(timezone.utc).astimezone(EAST).strftime('%Y-%m-%d %H:%M ET')
    dates = slate_dates()
    print('Slate dates:', sorted(dates) or 'unknown')
    tr = TeamResolver()
    rows = []
    ok = 0
    try:
        rows.extend(fetch_prizepicks(tr, dates, updated))
        ok += 1
    except Exception as e:
        print('PrizePicks props failed:', e)
    try:
        rows.extend(fetch_fanduel(tr, dates, updated))
        ok += 1
    except Exception as e:
        print('FanDuel sportsbook props failed:', e)
    if not rows:
        print('No current prop rows fetched; leaving existing %s unchanged.' % OUT)
        return 0
    rows.sort(key=lambda r: (r['date'], r['player'], r['market'], r['source']))
    with open(OUT, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    players = {(r['date'], base_key(r['player'])) for r in rows}
    print('Wrote %d prop rows for %d players to %s' % (len(rows), len(players), OUT))
    return 0


if __name__ == '__main__':
    sys.exit(main())
