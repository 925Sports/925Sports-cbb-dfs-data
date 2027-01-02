#!/usr/bin/env python3
"""Fail if CBB ownership is flattened by identical caps or slate sums are off."""

import csv
import sys
from collections import Counter, defaultdict


def num(v):
    try:
        return float(str(v).strip() or 0)
    except Exception:
        return 0.0


def seat_of(r):
    st = r.get('Slate Type') or ''
    if st.startswith('Showdown'):
        return 'cpt' if (r.get('Position') or '').upper() == 'CPT' else 'flex'
    return 'classic'


def main():
    rows = list(csv.DictReader(open('cbb_stats.csv', encoding='utf-8')))
    groups = defaultdict(list)
    for r in rows:
        groups[(r.get('Date') or '', r.get('Role') or '', seat_of(r))].append(r)
    targets = {'classic': 800.0, 'cpt': 100.0, 'flex': 500.0}
    errors = []
    for key, rs in sorted(groups.items()):
        seat = key[2]
        target = targets[seat]
        gpp = sum(num(r.get('Ownership')) for r in rs)
        cash = sum(num(r.get('Cash Ownership')) for r in rs)
        if abs(gpp - target) > 2.0:
            errors.append('%s GPP sum %.1f != %.0f' % (key, gpp, target))
        if abs(cash - target) > 3.0:
            errors.append('%s cash sum %.1f != %.0f' % (key, cash, target))
        for r in rs:
            if (r.get('Injury Status') or '').upper() == 'OUT' and num(r.get('Ownership')) > 0.01:
                errors.append('%s OUT player %s has ownership %s' % (key, r.get('Player Name'), r.get('Ownership')))
        for r in rs:
            own = num(r.get('Ownership'))
            cash = num(r.get('Cash Ownership'))
            if own >= 99.0 or cash >= 99.0:
                errors.append('%s %s ownership is %.2f / cash %.2f, which is not realistic' % (key, r.get('Player Name'), own, cash))
            if seat == 'flex' and (own >= 85.0 or cash >= 90.0):
                errors.append('%s %s showdown UTIL ownership %.2f / cash %.2f is too high' % (key, r.get('Player Name'), own, cash))
        owns = [round(num(r.get('Ownership')), 2) for r in rs if num(r.get('Ownership')) > 1.0]
        if not owns:
            continue
        top = max(owns)
        tied = [r for r in rs if abs(num(r.get('Ownership')) - top) < 0.001 and num(r.get('Ownership')) > 1.0]
        if len(tied) >= 8:
            fps = {round(num(r.get('Projected FP')), 2) for r in tied}
            if len(fps) >= 4:
                errors.append('%s has %d players tied at %.2f%% ownership with %d different projections' % (
                    key, len(tied), top, len(fps)))
        counts = Counter(round(num(r.get('Ownership')), 2) for r in rs if num(r.get('Ownership')) >= 5)
        for own, n in counts.items():
            if n >= 6:
                fps = {round(num(r.get('Projected FP')), 2) for r in rs if abs(num(r.get('Ownership')) - own) < 0.001}
                if len(fps) >= 4:
                    errors.append('%s has %d players tied at %.2f%% with differing projections' % (key, n, own))
    if errors:
        print('Ownership regression check failed:')
        for e in errors:
            print(' -', e)
        return 1
    print('Ownership regression check passed for %d slate seats' % len(groups))
    return 0


if __name__ == '__main__':
    sys.exit(main())
