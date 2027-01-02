#!/usr/bin/env python3
"""
Detect late-news status flips on the current CBB slate and write late_news_alerts.json.

State lives in late_news_state.json. The first time a slate or player is seen, statuses
are recorded and no alert is emitted. Later flips to OUT, DOUBTFUL, or LIKELY OUT create
one stable alert id: <slate role>|<draftable id>|<new status>.
"""

import csv
import json
import os
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo('America/New_York')
except Exception:
    EAST = timezone(timedelta(hours=-5))

STATS = 'cbb_stats.csv'
STATE = 'late_news_state.json'
OUT = 'late_news_alerts.json'
ALERT_STATUSES = {'OUT', 'DOUBTFUL', 'LIKELY OUT'}
SEVERITY = {
    '': 0,
    'PROBABLE': 1,
    'QUESTIONABLE': 2,
    'GTD': 2,
    'LIKELY OUT': 3,
    'DOUBTFUL': 4,
    'OUT': 5,
}


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def num(v):
    try:
        return float(str(v).replace(',', '').strip() or 0)
    except Exception:
        return 0.0


def norm_status(s):
    s = (s or '').strip().upper()
    if s in ('O', 'IR', 'IL'):
        return 'OUT'
    if s.startswith('DOUBT') or s == 'D':
        return 'DOUBTFUL'
    if 'LIKELY OUT' in s:
        return 'LIKELY OUT'
    if s in ('Q', 'GTD', 'GAME TIME DECISION'):
        return 'QUESTIONABLE'
    return s


def parse_start(s):
    s = (s or '').strip()
    for fmt in ('%m/%d/%Y %I:%M%p', '%m/%d/%Y %I:%M %p'):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=EAST)
        except ValueError:
            continue
    return None


def pos_tokens(pos):
    pos = (pos or '').upper().strip()
    if pos in ('CPT', 'UTIL'):
        return {pos}
    parts = [p for p in pos.replace('-', '/').split('/') if p]
    return set(parts) or {pos}


def eligible(a, b):
    return bool(pos_tokens(a) & pos_tokens(b))


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print('Could not read %s: %s' % (path, e))
        return default


def write_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)
        f.write('\n')
    os.replace(tmp, path)


def load_rows():
    if not os.path.exists(STATS):
        return []
    with open(STATS, encoding='utf-8') as f:
        return list(csv.DictReader(f))


def slate_lock_times(rows):
    earliest = {}
    latest = {}
    for r in rows:
        role = r.get('Role') or ''
        st = parse_start(r.get('Game Start Time'))
        if not role or not st:
            continue
        if role not in earliest or st < earliest[role]:
            earliest[role] = st
        if role not in latest or st > latest[role]:
            latest[role] = st
    return earliest, latest


def pivots_for(player, pool, prev_players):
    sal = num(player.get('Salary'))
    pos = player.get('Position') or ''
    team = (player.get('Team') or '').upper()
    did = str(player.get('Draftable ID') or '')
    cands = []
    for r in pool:
        if str(r.get('Draftable ID') or '') == did:
            continue
        if (r.get('Role') or '') != (player.get('Role') or ''):
            continue
        st = norm_status(r.get('Injury Status'))
        if st == 'OUT':
            continue
        proj = num(r.get('Projected FP'))
        if proj <= 0:
            continue
        if not eligible(pos, r.get('Position')):
            continue
        csal = num(r.get('Salary'))
        if csal > sal + 700:
            continue
        prev = prev_players.get(str(r.get('Draftable ID') or '')) or {}
        gained = num(r.get('Projected Minutes')) - num(prev.get('minutes'))
        teammate_gain = (r.get('Team') or '').upper() == team and gained >= 0.4
        similar = csal >= sal - 700
        value = proj / (csal / 1000.0) if csal > 0 else 0.0
        cands.append({
            'player': r.get('Player Name') or '',
            'team': r.get('Team') or '',
            'pos': r.get('Position') or '',
            'salary': int(csal),
            'proj': round(proj, 2),
            'value': round(value, 2),
            'own': round(num(r.get('Ownership')), 2),
            '_gain': 1 if teammate_gain else 0,
            '_similar': 1 if similar else 0,
            '_proj': proj,
        })
    cands.sort(key=lambda x: (-x['_gain'], -x['_similar'], -x['_proj'], -x['value']))
    out = []
    for c in cands[:5]:
        c = dict(c)
        c.pop('_gain', None)
        c.pop('_similar', None)
        c.pop('_proj', None)
        out.append(c)
    return out


def main():
    rows = load_rows()
    if not rows:
        print('No cbb_stats.csv rows; leaving late news files unchanged.')
        return 0
    now = now_utc()
    detected = iso(now)
    state = load_json(STATE, {})
    slates = state.setdefault('slates', {})
    alerts = state.setdefault('alerts', [])
    known_ids = {a.get('id') for a in alerts}
    earliest, latest = slate_lock_times(rows)

    by_role = {}
    for r in rows:
        by_role.setdefault(r.get('Role') or '', []).append(r)

    new_alerts = 0
    for role, pool in by_role.items():
        if not role:
            continue
        slate_state = slates.get(role)
        first_slate = slate_state is None
        if first_slate:
            slate_state = {'first_seen': detected, 'players': {}}
            slates[role] = slate_state
        prev_players = slate_state.setdefault('players', {})
        for r in pool:
            did = str(r.get('Draftable ID') or '').strip()
            if not did:
                continue
            status = norm_status(r.get('Injury Status'))
            proj = num(r.get('Projected FP'))
            prev = prev_players.get(did)
            if prev is None:
                prev_players[did] = {
                    'status': status,
                    'proj': proj,
                    'minutes': num(r.get('Projected Minutes')),
                    'name': r.get('Player Name') or '',
                    'team': r.get('Team') or '',
                    'pos': r.get('Position') or '',
                    'salary': int(num(r.get('Salary'))),
                }
                continue
            old = norm_status(prev.get('status'))
            if (not first_slate) and status in ALERT_STATUSES and status != old and SEVERITY.get(status, 0) > SEVERITY.get(old, 0):
                aid = '%s|%s|%s' % (role, did, status)
                if aid not in known_ids:
                    start = parse_start(r.get('Game Start Time'))
                    lock = start.strftime('%Y-%m-%d %I:%M %p ET') if start else (r.get('Game Start Time') or '')
                    before = num(prev.get('proj'))
                    if before <= 0:
                        before = proj
                    alert = {
                        'id': aid,
                        'slate': role,
                        'lock': lock,
                        'tip': lock,
                        'slate_lock': earliest[role].strftime('%Y-%m-%d %I:%M %p ET') if role in earliest else '',
                        'player': r.get('Player Name') or '',
                        'team': r.get('Team') or '',
                        'pos': r.get('Position') or '',
                        'salary': int(num(r.get('Salary'))),
                        'old_status': old,
                        'new_status': status,
                        'source': r.get('Injury Source') or '',
                        'note': r.get('Injury Note') or '',
                        'detected': detected,
                        'proj_before': round(before, 2),
                        'pivots': pivots_for(r, pool, prev_players),
                    }
                    alerts.append(alert)
                    known_ids.add(aid)
                    new_alerts += 1
            kept_proj = proj if proj > 0 else num(prev.get('proj'))
            prev_players[did] = {
                'status': status,
                'proj': kept_proj,
                'minutes': num(r.get('Projected Minutes')),
                'name': r.get('Player Name') or '',
                'team': r.get('Team') or '',
                'pos': r.get('Position') or '',
                'salary': int(num(r.get('Salary'))),
            }

    kept = []
    current_roles = set(by_role)
    for a in alerts:
        role = a.get('slate') or ''
        try:
            det = datetime.fromisoformat(str(a.get('detected') or '').replace('Z', '+00:00'))
        except Exception:
            det = now
        recent = (now - det) <= timedelta(hours=24)
        last = latest.get(role)
        unlocked = role in current_roles and (last is None or now < last.astimezone(timezone.utc))
        if unlocked or recent:
            kept.append(a)
    state['alerts'] = kept
    state['updated'] = detected
    # Drop state for slates that left the pool and whose alerts have aged out.
    for role in list(slates):
        if role not in current_roles and not any(a.get('slate') == role for a in kept):
            slates.pop(role, None)

    write_json(STATE, state)
    for a in kept:
        a.setdefault('tip', a.get('lock', ''))
        if not a.get('slate_lock') and a.get('slate') in earliest:
            a['slate_lock'] = earliest[a['slate']].strftime('%Y-%m-%d %I:%M %p ET')
    newest = max(kept, key=lambda a: str(a.get('detected') or '')) if kept else None
    write_json(OUT, {'updated': detected, 'count': len(kept),
                     'latest_id': (newest or {}).get('id', ''),
                     'latest_detected': (newest or {}).get('detected', ''),
                     'alerts': kept})
    print('Late news: %d new alerts, %d kept' % (new_alerts, len(kept)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
