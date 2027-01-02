#!/usr/bin/env python3
"""
Backtest CBB pre-lock projected GPP ownership against actual contest ownership.

Pre-lock projections come from git history of cbb_stats.csv: the last commit
strictly before the slate lock (earliest game start on that slate, America/New_York).
Actuals come from backtest/ownership_actuals.csv (DK contest exports and/or public
contest ownership). Players on the slate who are absent from a contest are treated
as 0% owned. Multiple contests on the same slate are averaged.

Usage:
  python3 backtest/backtest_ownership.py
  python3 backtest/backtest_ownership.py --actuals backtest/ownership_actuals.csv
"""

import argparse
import csv
import io
import math
import os
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cbb_common import base_key  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo('America/New_York')
except Exception:
    EAST = timezone(timedelta(hours=-5))


def num(v):
    try:
        return float(str(v).replace('%', '').replace(',', '').strip() or 0)
    except Exception:
        return 0.0


def parse_game_start_utc(start_str):
    s = (start_str or '').strip()
    if not s:
        return None, ''
    for fmt in ('%m/%d/%Y %I:%M%p', '%m/%d/%Y %I:%M %p', '%Y-%m-%d %H:%M', '%m/%d/%Y %H:%M'):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=EAST)
            return dt.astimezone(timezone.utc), dt.date().isoformat()
        except ValueError:
            continue
    return None, ''


def reconstruct_prelock_ownership():
    raw = subprocess.check_output(
        ['git', 'log', '--reverse', '--format=%H %aI', '--', 'cbb_stats.csv'],
        cwd=REPO_ROOT, text=True,
    ).strip()
    commits = [line.split(' ', 1) for line in raw.splitlines() if line.strip()]
    latest = {}
    for sha, ts_str in commits:
        commit_utc = datetime.fromisoformat(ts_str.replace('Z', '+00:00')).astimezone(timezone.utc)
        try:
            text = subprocess.check_output(
                ['git', 'show', '%s:cbb_stats.csv' % sha],
                cwd=REPO_ROOT, text=True, stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            continue
        rows = list(csv.DictReader(io.StringIO(text)))
        locks = {}
        for r in rows:
            start_utc, date_iso = parse_game_start_utc(r.get('Game Start Time'))
            if not start_utc or not date_iso:
                continue
            key = (date_iso, r.get('Role') or '')
            if key not in locks or start_utc < locks[key]:
                locks[key] = start_utc
        for r in rows:
            start_utc, date_iso = parse_game_start_utc(r.get('Game Start Time'))
            if not start_utc or not date_iso:
                continue
            role = r.get('Role') or ''
            lock = locks.get((date_iso, role), start_utc)
            if commit_utc >= lock:
                continue
            did = str(r.get('Draftable ID') or '').strip()
            latest[(date_iso, role, did)] = r
    return latest, len(commits)


def load_actuals(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding='utf-8') as f:
        return list(csv.DictReader(f))


def metrics(pairs):
    n = len(pairs)
    if not n:
        return None
    mae = sum(abs(p - a) for p, a in pairs) / n
    rmse = math.sqrt(sum((p - a) ** 2 for p, a in pairs) / n)
    bias = sum(p - a for p, a in pairs) / n
    mp = sum(p for p, _ in pairs) / n
    ma = sum(a for _, a in pairs) / n
    nume = sum((p - mp) * (a - ma) for p, a in pairs)
    dp = math.sqrt(sum((p - mp) ** 2 for p, _ in pairs))
    da = math.sqrt(sum((a - ma) ** 2 for _, a in pairs))
    corr = nume / (dp * da) if dp > 0 and da > 0 else 0.0
    return {'n': n, 'mae': mae, 'rmse': rmse, 'bias': bias, 'corr': corr, 'mean_pred': mp, 'mean_act': ma}


def fmt(label, m):
    if not m:
        return '%-28s n=0' % label
    return ('%-28s n=%4d | MAE=%5.2f | RMSE=%5.2f | Bias=%+5.2f | r=%5.3f | pred=%5.2f act=%5.2f'
            % (label, m['n'], m['mae'], m['rmse'], m['bias'], m['corr'], m['mean_pred'], m['mean_act']))


def allocate(scores, target, cap):
    n = len(scores)
    own = [0.0] * n
    free = [i for i, s in enumerate(scores) if s > 0]
    remaining = float(target)
    while free and remaining > 1e-9:
        tot = sum(scores[i] for i in free)
        if tot <= 0:
            break
        newly = [i for i in free if remaining * scores[i] / tot > cap + 1e-9]
        if not newly:
            for i in free:
                own[i] = remaining * scores[i] / tot
            break
        for i in newly:
            own[i] = cap
            remaining -= cap
            free.remove(i)
    return own


def model_score(fp, sal, is_cpt=False):
    sal_eff = sal / 1.5 if is_cpt else sal
    if sal_eff <= 0 or fp <= 0:
        return 0.0
    val = fp / (sal_eff / 1000.0)
    z = 0.22 * fp + 0.30 * val + 0.30 * (sal_eff / 1000.0)
    if z < -8.0:
        z = -8.0
    if z <= 8.0:
        return math.exp(z)
    return math.exp(8.0) * (1.0 + 0.10 * (z - 8.0))


def old_score(fp, sal, is_cpt=False):
    sal_eff = sal / 1.5 if is_cpt else sal
    if sal_eff <= 0 or fp <= 0:
        return 0.0
    val = fp / (sal_eff / 1000.0)
    return math.exp(max(-4.0, min(6.0, (val - 3.4) * 0.8 + (fp - 18.0) * 0.05)))


def seat_of(row):
    st = row.get('Slate Type') or ''
    pos = (row.get('Position') or '').upper()
    if st.startswith('Showdown'):
        return 'cpt' if pos == 'CPT' else 'flex'
    return 'classic'


def build_joined(prelock, actuals):
    contests = defaultdict(list)
    for a in actuals:
        if not a.get('draftable_id') or not a.get('slate_role'):
            continue
        if (a.get('slate_type') or '') and a.get('slate_type') != 'Classic' and not str(a.get('slate_type')).startswith('Showdown'):
            continue
        contests[(a['date'], a['slate_role'], a.get('contest') or '', a.get('source') or '')].append(a)

    slates = defaultdict(list)
    for (ds, role, did), r in prelock.items():
        slates[(ds, role)].append(r)

    joined = []
    coverage = []
    for (ds, role), players in sorted(slates.items()):
        keys = [k for k in contests if k[0] == ds and k[1] == role]
        if not keys:
            continue
        # Prefer DK exports over third-party rows for the same slate.
        dk_keys = [k for k in keys if k[3] == 'dk_contest_csv']
        use = dk_keys or keys
        avg = defaultdict(float)
        for ck in use:
            m = {}
            for a in contests[ck]:
                m[str(a['draftable_id'])] = num(a.get('actual_own'))
            for p in players:
                did = str(p.get('Draftable ID') or '')
                # Showdown CPT and UTIL are different draftable IDs.
                avg[(did, seat_of(p))] += m.get(did, 0.0)
        nc = len(use)
        coverage.append((ds, role, nc, len(players), players[0].get('Slate Type') or ''))
        for p in players:
            did = str(p.get('Draftable ID') or '')
            joined.append({
                'date': ds,
                'role': role,
                'did': did,
                'name': p.get('Player Name') or '',
                'team': p.get('Team') or '',
                'pos': p.get('Position') or '',
                'seat': seat_of(p),
                'sal': num(p.get('Salary')),
                'fp': num(p.get('Projected FP')),
                'mins': num(p.get('Projected Minutes')),
                'own': num(p.get('Ownership')),
                'act': avg[(did, seat_of(p))] / nc,
            })
    return joined, coverage


def recompute(joined, score_fn, redistribute=True):
    groups = defaultdict(list)
    for i, r in enumerate(joined):
        groups[(r['date'], r['role'], r['seat'])].append(i)
    preds = [0.0] * len(joined)
    targets = {'classic': 800.0, 'cpt': 100.0, 'flex': 500.0}
    caps = {'classic': 70.0, 'cpt': 70.0, 'flex': 70.0}
    for key, idxs in groups.items():
        seat = key[2]
        scores = [score_fn(joined[i]['fp'], joined[i]['sal'], seat == 'cpt') for i in idxs]
        if redistribute:
            vals = allocate(scores, targets[seat], caps[seat])
        else:
            tot = sum(scores) or 1.0
            vals = [min(caps[seat], (s / tot) * targets[seat]) if s > 0 else 0.0 for s in scores]
        for i, v in zip(idxs, vals):
            preds[i] = v
    return preds


def report_buckets(rows, pred_key):
    print('\nCalibration by actual-ownership bucket (%s)' % pred_key)
    edges = [(0, 2), (2, 5), (5, 10), (10, 20), (20, 40), (40, 101)]
    for lo, hi in edges:
        sub = [r for r in rows if lo <= r['act'] < hi]
        if not sub:
            continue
        m = metrics([(r[pred_key], r['act']) for r in sub])
        print('  act %2d-%-3d  n=%4d  MAE=%5.2f  Bias=%+6.2f  mean_pred=%5.2f  mean_act=%5.2f'
              % (lo, hi, m['n'], m['mae'], m['bias'], m['mean_pred'], m['mean_act']))
    print('\nCalibration by salary tier (%s)' % pred_key)
    tiers = [(0, 4000), (4000, 5500), (5500, 7000), (7000, 8500), (8500, 20000)]
    for lo, hi in tiers:
        sub = [r for r in rows if lo <= r['sal'] < hi]
        if not sub:
            continue
        m = metrics([(r[pred_key], r['act']) for r in sub])
        print('  sal %4d-%-5d n=%4d  MAE=%5.2f  Bias=%+6.2f  r=%5.3f  mean_pred=%5.2f  mean_act=%5.2f'
              % (lo, hi, m['n'], m['mae'], m['bias'], m['corr'], m['mean_pred'], m['mean_act']))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--actuals', default=os.path.join(REPO_ROOT, 'backtest', 'ownership_actuals.csv'))
    args = ap.parse_args()

    prelock, n_commits = reconstruct_prelock_ownership()
    actuals = load_actuals(args.actuals)
    print('Prelock player-slate rows: %d from %d cbb_stats.csv commits' % (len(prelock), n_commits))
    print('Actual ownership rows: %d' % len(actuals))

    print('\nSlate ownership sums in the pre-lock snapshot')
    sums = defaultdict(lambda: defaultdict(float))
    counts = defaultdict(lambda: defaultdict(int))
    for (ds, role, did), r in prelock.items():
        seat = seat_of(r)
        sums[(ds, role)][seat] += num(r.get('Ownership'))
        counts[(ds, role)][seat] += 1
    for key in sorted(sums):
        parts = ', '.join('%s n=%d sum=%.1f' % (seat, counts[key][seat], sums[key][seat]) for seat in sorted(sums[key]))
        print('  %s | %s | %s' % (key[0], key[1], parts))

    if not actuals:
        print('\nNo actual ownership rows yet. Drop DK contest standings exports into contests/ and run ingest_contests.py.')
        return 0

    joined, coverage = build_joined(prelock, actuals)
    print('\nJoined slates')
    for ds, role, nc, nplayers, st in coverage:
        print('  %s | %s | contests=%d | players=%d | %s' % (ds, role, nc, nplayers, st))
    if not joined:
        print('No overlap between pre-lock slates and actual ownership.')
        return 0

    classic = [r for r in joined if r['seat'] == 'classic']
    print('\nPublished pre-lock Ownership vs actual')
    print(fmt('all joined', metrics([(r['own'], r['act']) for r in joined])))
    print(fmt('classic', metrics([(r['own'], r['act']) for r in classic])))
    for d in sorted({r['date'] for r in classic}):
        sub = [r for r in classic if r['date'] == d]
        print(fmt('  ' + d, metrics([(r['own'], r['act']) for r in sub])))

    new_preds = recompute(classic, model_score, True)
    old_preds = recompute(classic, old_score, False)
    for r, p in zip(classic, new_preds):
        r['model'] = p
    for r, p in zip(classic, old_preds):
        r['old_model'] = p

    print('\nRecalibrated model recomputed from pre-lock projection and salary')
    print(fmt('previous formula', metrics([(r['old_model'], r['act']) for r in classic])))
    print(fmt('recalibrated formula', metrics([(r['model'], r['act']) for r in classic])))
    train = {'2026-12-19', '2026-12-20', '2026-12-21', '2026-12-22', '2026-12-23'}
    test = {'2026-12-28', '2026-12-29', '2026-12-31'}
    for label, dates in (('train Dec 19-23', train), ('holdout Dec 28-31', test)):
        sub = [r for r in classic if r['date'] in dates]
        print(fmt(label + ' published', metrics([(r['own'], r['act']) for r in sub])))
        print(fmt(label + ' recalibrated', metrics([(r['model'], r['act']) for r in sub])))

    report_buckets(classic, 'own')
    report_buckets(classic, 'model')

    print('\nTop misses, published pre-lock Ownership')
    for r in sorted(classic, key=lambda x: -abs(x['own'] - x['act']))[:12]:
        print('  %s %-24s sal=%5.0f fp=%5.1f pred=%5.1f act=%5.1f err=%+6.1f'
              % (r['date'], r['name'][:24], r['sal'], r['fp'], r['own'], r['act'], r['own'] - r['act']))
    print('\nTop misses, recalibrated model')
    for r in sorted(classic, key=lambda x: -abs(x['model'] - x['act']))[:12]:
        print('  %s %-24s sal=%5.0f fp=%5.1f pred=%5.1f act=%5.1f err=%+6.1f'
              % (r['date'], r['name'][:24], r['sal'], r['fp'], r['model'], r['act'], r['model'] - r['act']))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
