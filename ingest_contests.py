#!/usr/bin/env python3
"""
Build backtest/ownership_actuals.csv for CBB DFS ownership calibration.

Sources:
  1. DraftKings Export contest standings CSV or ZIP files dropped in contests/.
     Expected player columns: Player, Roster Position, %Drafted, FPTS.
  2. Public LineStar CBB ownership data (no login), for completed slates.
     Pass --no-linestar to skip.

Each actual row is mapped to a historical cbb_stats.csv Draftable ID / slate Role
by player name, date, and slate overlap.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from collections import defaultdict

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cbb_common import base_key  # noqa: E402

OUT = os.path.join(ROOT, 'backtest', 'ownership_actuals.csv')
CONTESTS = os.path.join(ROOT, 'contests')
FIELDS = [
    'date', 'slate_role', 'slate_type', 'player', 'team', 'position',
    'draftable_id', 'salary', 'actual_own', 'fpts', 'contest', 'source',
    'contest_entries',
]


def parse_pct(v):
    s = str(v or '').strip().replace('%', '').replace(',', '')
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_num(v):
    s = str(v or '').strip().replace(',', '')
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def date_from_name(name):
    base = os.path.basename(name)
    m = re.search(r'(20\d{2})[-_]?(\d{2})[-_]?(\d{2})', base)
    if m:
        return '%s-%s-%s' % (m.group(1), m.group(2), m.group(3))
    m = re.search(r'(\d{1,2})[-_](\d{1,2})[-_](20\d{2})', base)
    if m:
        return '%s-%02d-%02d' % (m.group(3), int(m.group(1)), int(m.group(2)))
    return ''


def slate_hint_from_name(name):
    b = os.path.basename(name).lower()
    if 'showdown' in b or 'captain' in b:
        return 'showdown'
    if 'classic' in b:
        return 'classic'
    return ''


def read_contest_tables(path):
    low = path.lower()
    if low.endswith('.zip'):
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.filename.lower().endswith('.csv') and not info.is_dir():
                    yield info.filename, zf.read(info).decode('utf-8-sig', errors='replace')
    elif low.endswith('.csv'):
        with open(path, encoding='utf-8-sig', errors='replace') as f:
            yield os.path.basename(path), f.read()


def parse_dk_standings(text):
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    header_idx = None
    header = None
    for i, row in enumerate(rows[:12]):
        cells = [c.strip() for c in row]
        if 'Player' in cells and any(c.replace(' ', '') == '%Drafted' for c in cells):
            header_idx = i
            header = cells
            break
    if header is None:
        return []
    player_i = header.index('Player')
    pos_i = header.index('Roster Position') if 'Roster Position' in header else None
    own_i = None
    for i, h in enumerate(header):
        if h.replace(' ', '') == '%Drafted':
            own_i = i
            break
    fpts_i = header.index('FPTS') if 'FPTS' in header else None
    out = []
    for row in rows[header_idx + 1:]:
        if player_i >= len(row):
            continue
        name = (row[player_i] or '').strip()
        if not name or name.lower() == 'player':
            continue
        own = parse_pct(row[own_i]) if own_i is not None and own_i < len(row) else None
        if own is None:
            continue
        pos = (row[pos_i] or '').strip() if pos_i is not None and pos_i < len(row) else ''
        fpts = parse_num(row[fpts_i]) if fpts_i is not None and fpts_i < len(row) else None
        out.append({'player': name, 'position': pos, 'actual_own': own, 'fpts': fpts})
    return out


def git_stats_snapshots():
    raw = subprocess.check_output(
        ['git', 'log', '--format=%H', '--', 'cbb_stats.csv'],
        cwd=ROOT, text=True,
    ).strip().splitlines()
    snaps = []
    for sha in raw:
        try:
            txt = subprocess.check_output(
                ['git', 'show', '%s:cbb_stats.csv' % sha],
                cwd=ROOT, text=True, stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            continue
        snaps.append(list(csv.DictReader(io.StringIO(txt))))
    cur = os.path.join(ROOT, 'cbb_stats.csv')
    if os.path.exists(cur):
        snaps.append(list(csv.DictReader(open(cur, encoding='utf-8'))))
    return snaps


def iso_from_stats_date(date_s, start_s):
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', str(start_s or ''))
    if m:
        return '%s-%02d-%02d' % (m.group(3), int(m.group(1)), int(m.group(2)))
    m = re.match(r'(\d{1,2})/(\d{1,2})$', str(date_s or '').strip())
    if m:
        month = int(m.group(1))
        year = 2026 if month >= 11 else 2027
        return '%s-%02d-%02d' % (year, month, int(m.group(2)))
    return ''


def build_pool_index(snaps):
    idx = defaultdict(dict)
    for rows in snaps:
        for r in rows:
            name = (r.get('Player Name') or '').strip()
            if not name:
                continue
            ds = iso_from_stats_date(r.get('Date'), r.get('Game Start Time'))
            if not ds:
                continue
            did = str(r.get('Draftable ID') or '').strip()
            role = r.get('Role') or ''
            key = (did, role, (r.get('Position') or ''))
            idx[(ds, base_key(name))][key] = {
                'date': ds,
                'name': name,
                'team': (r.get('Team') or '').upper(),
                'position': (r.get('Position') or '').upper(),
                'slate_type': r.get('Slate Type') or '',
                'slate_role': role,
                'draftable_id': did,
                'salary': r.get('Salary') or '',
            }
    return {k: list(v.values()) for k, v in idx.items()}


def role_candidates(pool, date, name):
    if date:
        return list(pool.get((date, base_key(name))) or [])
    hits = []
    bk = base_key(name)
    for (ds, key), rows in pool.items():
        if key == bk:
            hits.extend(rows)
    return hits


def assign_contest_role(pool, parsed, date, hint):
    """Pick the slate Role whose player pool overlaps this contest most."""
    scores = defaultdict(float)
    dates_seen = defaultdict(set)
    for p in parsed:
        pos = (p.get('position') or '').upper()
        for c in role_candidates(pool, date, p['player']):
            st = (c['slate_type'] or '').lower()
            cp = c['position']
            if hint == 'showdown' and not st.startswith('showdown'):
                continue
            if hint == 'classic' and st != 'classic':
                continue
            if pos == 'CPT' and cp != 'CPT':
                continue
            if pos in ('UTIL', 'FLEX') and st.startswith('showdown') and cp == 'CPT':
                continue
            if pos and pos not in ('CPT', 'UTIL', 'FLEX') and st.startswith('showdown'):
                continue
            key = (c['date'], c['slate_role'])
            scores[key] += 1.0
            dates_seen[c['date']].add(c['slate_role'])
    if not scores:
        return date, ''
    best = max(scores.items(), key=lambda kv: kv[1])
    return best[0]


def choose_pool_row(cands, position, slate_hint, role=''):
    if role:
        same = [c for c in cands if c['slate_role'] == role]
        if same:
            cands = same
        else:
            return None
    hint = (slate_hint or '').lower()
    if hint == 'classic':
        classic = [c for c in cands if (c.get('slate_type') or '') == 'Classic']
        if not classic:
            return None
        cands = classic
    elif hint == 'showdown':
        sd = [c for c in cands if str(c.get('slate_type') or '').startswith('Showdown')]
        if not sd:
            return None
        cands = sd
    if not cands:
        return None
    pos = (position or '').upper()
    hint = (slate_hint or '').lower()
    scored = []
    for c in cands:
        score = 0
        st = (c['slate_type'] or '').lower()
        cp = c['position']
        if hint == 'showdown' and st.startswith('showdown'):
            score += 5
        if hint == 'classic' and st == 'classic':
            score += 5
        if pos == 'CPT' and cp == 'CPT':
            score += 8
        elif pos in ('UTIL', 'FLEX') and st.startswith('showdown') and cp != 'CPT':
            score += 6
        elif pos and pos not in ('CPT', 'UTIL', 'FLEX') and st == 'classic':
            score += 4
        elif not pos and st == 'classic':
            score += 2
        scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    return scored[0][1]


def _old_choose_pool_row(cands, position, slate_hint):
    if not cands:
        return None
    pos = (position or '').upper()
    hint = (slate_hint or '').lower()
    scored = []
    for c in cands:
        score = 0
        st = (c['slate_type'] or '').lower()
        cp = c['position']
        if hint == 'showdown' and st.startswith('showdown'):
            score += 5
        if hint == 'classic' and st == 'classic':
            score += 5
        if pos == 'CPT' and cp == 'CPT':
            score += 8
        elif pos in ('UTIL', 'FLEX') and st.startswith('showdown') and cp != 'CPT':
            score += 6
        elif pos and pos not in ('CPT', 'UTIL', 'FLEX') and st == 'classic':
            score += 4
        elif not pos and st == 'classic':
            score += 2
        scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    return scored[0][1]


def load_contest_files(pool):
    out = []
    if not os.path.isdir(CONTESTS):
        return out
    files = []
    for dirpath, _, names in os.walk(CONTESTS):
        for n in names:
            if n.lower().endswith(('.csv', '.zip')) and not n.startswith('.'):
                files.append(os.path.join(dirpath, n))
    for path in sorted(files):
        file_date = date_from_name(path)
        hint = slate_hint_from_name(path)
        for src_name, text in read_contest_tables(path):
            parsed = parse_dk_standings(text)
            contest = os.path.splitext(os.path.basename(src_name))[0]
            src_date = date_from_name(src_name) or file_date
            src_hint = slate_hint_from_name(src_name) or hint
            matched = 0
            contest_date, contest_role = assign_contest_role(pool, parsed, src_date, src_hint)
            for p in parsed:
                resolved_date = contest_date or src_date
                cands = role_candidates(pool, resolved_date, p['player'])
                row = choose_pool_row(cands, p['position'], src_hint, contest_role)
                if row:
                    matched += 1
                out.append({
                    'date': (row or {}).get('date') or resolved_date,
                    'slate_role': (row or {}).get('slate_role') or '',
                    'slate_type': (row or {}).get('slate_type') or '',
                    'player': p['player'],
                    'team': (row or {}).get('team') or '',
                    'position': p['position'] or (row or {}).get('position') or '',
                    'draftable_id': (row or {}).get('draftable_id') or '',
                    'salary': (row or {}).get('salary') or '',
                    'actual_own': round(p['actual_own'], 2),
                    'fpts': '' if p['fpts'] is None else p['fpts'],
                    'contest': contest,
                    'source': 'dk_contest_csv',
                    'contest_entries': '',
                })
            print('Contest file %s: %d ownership rows, %d mapped' % (src_name, len(parsed), matched))
    return out


def fetch_linestar(pool):
    try:
        import requests
    except ImportError:
        print('requests not installed; skipping LineStar')
        return []
    H = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
    url = 'https://www.linestarapp.com/DesktopModules/DailyFantasyApi/API/Fantasy/GetSalariesV5'
    try:
        base = requests.get(url, headers=H, params={'site': 1, 'sport': 4}, timeout=40)
        base.raise_for_status()
        periods = base.json().get('Periods') or []
    except Exception as e:
        print('LineStar period list failed:', e)
        return []

    out = []
    for p in periods:
        sd = (p.get('StartDate') or '')[:10]
        if not sd or sd < '2026-12-19':
            continue
        pid = p.get('Id')
        try:
            jj = requests.get(url, headers=H, params={'site': 1, 'sport': 4, 'periodId': pid}, timeout=40).json()
        except Exception as e:
            print('LineStar period', pid, 'failed:', e)
            continue
        try:
            sc = json.loads(jj.get('SalaryContainerJson') or '{}')
        except Exception:
            sc = {}
        if sc.get('IsTruncated'):
            print('LineStar %s truncated (incomplete salaries); skipped' % sd)
            continue
        sals = {s.get('Id'): s for s in (sc.get('Salaries') or [])}
        own = jj.get('Ownership') or {}
        slate_meta = {s.get('Id'): s for s in (own.get('Slates') or [])}
        results = own.get('ContestResults') or []
        if not results:
            print('LineStar %s: no contest results' % sd)
            continue
        for c in results:
            ct = c.get('Contest') or {}
            od = c.get('OwnershipData') or []
            tracked = sum(float(x.get('Owned') or 0) for x in od)
            if tracked < 700:
                print('LineStar %s %s tracked %.1f; skipped as incomplete' % (sd, ct.get('ContestName'), tracked))
                continue
            slate = slate_meta.get(ct.get('SlateId')) or {}
            slate_name = slate.get('SlateName') or ''
            contest = ct.get('ContestName') or str(ct.get('ContestId') or '')
            mapped = 0
            for o in od:
                sal = sals.get(o.get('SalaryId')) or {}
                name = (sal.get('Name') or '').strip()
                if not name:
                    continue
                pos = (sal.get('POS') or '').strip()
                cands = pool.get((sd, base_key(name))) or []
                hint = 'showdown' if re.search(r'\bvs\b', slate_name, re.I) else 'classic'
                row = choose_pool_row(cands, pos, hint)
                if row:
                    mapped += 1
                out.append({
                    'date': sd,
                    'slate_role': (row or {}).get('slate_role') or slate_name,
                    'slate_type': (row or {}).get('slate_type') or '',
                    'player': name,
                    'team': (row or {}).get('team') or (sal.get('PTEAM') or ''),
                    'position': pos or (row or {}).get('position') or '',
                    'draftable_id': (row or {}).get('draftable_id') or '',
                    'salary': (row or {}).get('salary') or sal.get('SAL') or '',
                    'actual_own': round(float(o.get('Owned') or 0), 2),
                    'fpts': sal.get('PS') if sal.get('PS') not in (None, '') else '',
                    'contest': contest,
                    'source': 'linestar_public',
                    'contest_entries': ct.get('EntryCount') or '',
                })
            print('LineStar %s | %s | slate %s | rows %d | mapped %d | sum %.1f' % (
                sd, contest, slate_name, len(od), mapped, tracked))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--no-linestar', action='store_true')
    ap.add_argument('--out', default=OUT)
    args = ap.parse_args()

    snaps = git_stats_snapshots()
    pool = build_pool_index(snaps)
    rows = load_contest_files(pool)
    if not args.no_linestar:
        ls = fetch_linestar(pool)
        covered_dates_roles = {(r['date'], r['slate_role']) for r in rows if r['source'] == 'dk_contest_csv'}
        for r in ls:
            if (r['date'], r['slate_role']) in covered_dates_roles:
                continue
            rows.append(r)

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print('Wrote %d rows to %s' % (len(rows), args.out))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
