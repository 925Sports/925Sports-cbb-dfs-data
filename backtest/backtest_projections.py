#!/usr/bin/env python3
"""
Backtest CBB DFS pre-lock projections from git history of cbb_stats.csv against
actual DraftKings fantasy points computed from cbb_game_log.csv.

Usage:
  python3 backtest/backtest_projections.py
  python3 backtest/backtest_projections.py --export-csv backtest/prelock_dataset.csv
  python3 backtest/backtest_projections.py --append-history backtest/accuracy_history.csv
"""

import argparse
import csv
import io
import json
import math
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cbb_common import base_key, tight_key, num

try:
    from zoneinfo import ZoneInfo
    EAST = ZoneInfo("America/New_York")
except Exception:
    EAST = timezone(timedelta(hours=-5))


def dk_actual_fp(r):
    """Official DraftKings CBB scoring: PTS 1, 3PM 0.5, REB 1.25, AST 1.5,
    STL 2, BLK 2, TO -0.5, DD +1.5 / TD +3.0 (max one bonus)."""
    pts = num(r.get("PTS"))
    fg3 = num(r.get("3sPM"))
    reb = num(r.get("REB"))
    ast = num(r.get("AST"))
    stl = num(r.get("STL"))
    blk = num(r.get("BLK"))
    tov = num(r.get("TOV"))
    cats = sum(1 for x in (pts, reb, ast, stl, blk) if x >= 10.0)
    bonus = 3.0 if cats >= 3 else (1.5 if cats >= 2 else 0.0)
    return round(pts + 0.5 * fg3 + 1.25 * reb + 1.5 * ast + 2.0 * stl + 2.0 * blk - 0.5 * tov + bonus, 2)


def parse_game_start_utc(start_str):
    """Parse DK Game Start Time like "12/20/2026 02:00PM" (America/New_York) -> UTC datetime."""
    s = (start_str or "").strip()
    if not s:
        return None, ""
    for fmt in ("%m/%d/%Y %I:%M%p", "%m/%d/%Y %I:%M %p", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=EAST)
            return dt.astimezone(timezone.utc), dt.date().isoformat()
        except ValueError:
            continue
    return None, ""


def parse_log_date_iso(d):
    s = (d or "").strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        return "%s-%02d-%02d" % (m.group(3), int(m.group(1)), int(m.group(2)))
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    return ""


def load_team_map():
    path = os.path.join(REPO_ROOT, "cbb_team_map.json")
    if not os.path.exists(path):
        return {}, {}
    data = json.load(open(path, encoding="utf-8"))
    return data.get("dk_to_espn") or {}, data.get("by_date") or {}


def resolve_espn_team(team_dk, date_iso, dk_to_espn, by_date):
    t = (team_dk or "").upper()
    k = f"{date_iso}|{t}"
    if k in by_date:
        return by_date[k].upper()
    return dk_to_espn.get(t, t).upper()


def load_game_logs():
    """Load cbb_game_log.csv into date-indexed lookups."""
    path = os.path.join(REPO_ROOT, "cbb_game_log.csv")
    by_date_base = defaultdict(list)
    by_date_tight = defaultdict(list)
    log_dates = set()
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            ds = parse_log_date_iso(r.get("GAME DATE"))
            if not ds:
                continue
            log_dates.add(ds)
            rec = {
                "player": r.get("PLAYER") or "",
                "team": (r.get("TEAM") or "").upper(),
                "date": ds,
                "min": num(r.get("MIN")),
                "fp": dk_actual_fp(r),
                "fp_csv": num(r.get("FP")),
                "pts": num(r.get("PTS")),
                "reb": num(r.get("REB")),
                "ast": num(r.get("AST")),
                "stl": num(r.get("STL")),
                "blk": num(r.get("BLK")),
                "tov": num(r.get("TOV")),
                "fg3m": num(r.get("3sPM")),
                "pos": (r.get("POS") or "").upper(),
            }
            bk = base_key(rec["player"])
            tk = tight_key(rec["player"])
            by_date_base[(ds, bk)].append(rec)
            by_date_tight[(ds, tk)].append(rec)
    return by_date_base, by_date_tight, log_dates


def match_actual(name, espn_team, date_iso, by_date_base, by_date_tight):
    bk = base_key(name)
    cands = by_date_base.get((date_iso, bk)) or []
    if not cands:
        tk = tight_key(name)
        cands = by_date_tight.get((date_iso, tk)) or []
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    for c in cands:
        if c["team"] == espn_team:
            return c
    return None


def reconstruct_prelock_projections():
    """Walk git history of cbb_stats.csv in chronological order and keep the
    last commit strictly before each game start time."""
    raw = subprocess.check_output(
        ["git", "log", "--reverse", "--format=%H %aI", "--", "cbb_stats.csv"],
        cwd=REPO_ROOT, text=True
    ).strip()
    commits = [line.split(" ", 1) for line in raw.splitlines() if line.strip()]

    # Key: (date_iso, base_key, team_dk, is_classic, is_cpt) -> latest pre-lock row + meta
    latest = {}
    for sha, ts_str in commits:
        commit_utc = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(timezone.utc)
        try:
            text = subprocess.check_output(
                ["git", "show", f"{sha}:cbb_stats.csv"],
                cwd=REPO_ROOT, text=True, stderr=subprocess.DEVNULL
            )
        except subprocess.CalledProcessError:
            continue
        for r in csv.DictReader(io.StringIO(text)):
            name = (r.get("Player Name") or "").strip()
            if not name:
                continue
            start_utc, date_iso = parse_game_start_utc(r.get("Game Start Time"))
            if not start_utc or not date_iso:
                continue
            if commit_utc >= start_utc:
                continue
            pos = (r.get("Position") or "").upper()
            slate_type = r.get("Slate Type") or "Classic"
            is_classic = not slate_type.startswith("Showdown")
            is_cpt = (pos == "CPT")
            team_dk = (r.get("Team") or "").upper()
            bk = base_key(name)
            key = (date_iso, bk, team_dk, is_classic, is_cpt)
            lead_min = round((start_utc - commit_utc).total_seconds() / 60.0, 1)
            latest[key] = (r, sha[:8], ts_str, date_iso, lead_min)

    # Deduplicate to one row per (date_iso, base_key, team_dk):
    # prefer Classic non-CPT > Showdown non-CPT > Showdown CPT
    by_player_game = {}
    priority = lambda ic, cpt: (0 if ic and not cpt else (1 if not cpt else 2))
    for (date_iso, bk, team_dk, is_classic, is_cpt), val in latest.items():
        pg_key = (date_iso, bk, team_dk)
        pr = priority(is_classic, is_cpt)
        if pg_key not in by_player_game or pr < by_player_game[pg_key][0]:
            by_player_game[pg_key] = (pr, val)

    return [v[1] for v in by_player_game.values()], len(commits)


def calc_metrics(pairs):
    """pairs: list of (pred, actual)."""
    n = len(pairs)
    if n == 0:
        return None
    preds = [p for p, _ in pairs]
    acts = [a for _, a in pairs]
    errs = [p - a for p, a in pairs]
    mae = sum(abs(e) for e in errs) / n
    rmse = math.sqrt(sum(e * e for e in errs) / n)
    bias = sum(errs) / n
    mp = sum(preds) / n
    ma = sum(acts) / n
    num_c = sum((p - mp) * (a - ma) for p, a in pairs)
    dp = math.sqrt(sum((p - mp) ** 2 for p in preds))
    da = math.sqrt(sum((a - ma) ** 2 for a in acts))
    corr = (num_c / (dp * da)) if (dp > 0 and da > 0) else 0.0
    return {"n": n, "mae": mae, "rmse": rmse, "bias": bias, "corr": corr, "mean_pred": mp, "mean_act": ma}


def fmt_metrics(label, m):
    if not m:
        return f"{label:<24} n=0"
    return (f"{label:<24} n={m['n']:4d} | MAE={m['mae']:5.2f} | RMSE={m['rmse']:5.2f} | "
            f"Bias={m['bias']:+5.2f} | r={m['corr']:5.3f} | pred={m['mean_pred']:5.2f} act={m['mean_act']:5.2f}")


def sal_tier(sal):
    if sal >= 7500: return "$7.5k+"
    if sal >= 6000: return "$6.0k-$7.4k"
    if sal >= 4500: return "$4.5k-$5.9k"
    return "<$4.5k"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--export-csv", default="", help="Write joined pre-lock dataset CSV")
    ap.add_argument("--append-history", default="", help="Append summary row to accuracy history CSV")
    args = ap.parse_args()

    dk_to_espn, by_date = load_team_map()
    by_date_base, by_date_tight, log_dates = load_game_logs()
    prelock, n_commits = reconstruct_prelock_projections()

    matched = []
    unmatched_in_log_dates = []
    future_skipped = 0

    for r, sha, ts_str, date_iso, lead_min in prelock:
        if date_iso not in log_dates:
            future_skipped += 1
            continue
        name = (r.get("Player Name") or "").strip()
        team_dk = (r.get("Team") or "").upper()
        opp_dk = (r.get("Opp") or "").upper()
        espn_team = resolve_espn_team(team_dk, date_iso, dk_to_espn, by_date)
        espn_opp = resolve_espn_team(opp_dk, date_iso, dk_to_espn, by_date)
        act = match_actual(name, espn_team, date_iso, by_date_base, by_date_tight)
        pos = (r.get("Position") or "").upper()
        sal = int(num(r.get("Salary")))
        if pos == "CPT":
            sal = int(round(sal / 1.5))
        proj_fp = num(r.get("Projected FP"))
        comb_fp = num(r.get("Combined FP"))
        impl_fp = num(r.get("Implied FP"))
        proj_min = num(r.get("Projected Minutes"))
        floor = num(r.get("Floor"))
        ceil = num(r.get("Ceiling"))
        src = (r.get("Source") or "unknown").strip() or "unknown"
        msrc = (r.get("Minutes Source") or "unknown").strip() or "unknown"
        status = (r.get("Injury Status") or "").strip()
        if act is None:
            unmatched_in_log_dates.append({
                "date": date_iso, "name": name, "team_dk": team_dk, "espn_team": espn_team,
                "sal": sal, "proj_fp": proj_fp, "status": status, "src": src
            })
            continue
        matched.append({
            "date": date_iso, "commit": sha, "commit_ts": ts_str, "lead_min": lead_min,
            "name": name, "pos": pos, "team_dk": team_dk, "opp_dk": opp_dk,
            "espn_team": espn_team, "espn_opp": espn_opp, "salary": sal,
            "proj_fp": proj_fp, "comb_fp": comb_fp, "impl_fp": impl_fp,
            "proj_min": proj_min, "min_l5": num(r.get("Minutes L5")),
            "min_l10": num(r.get("Minutes L10")), "min_season": num(r.get("Minutes Season")),
            "gp": int(num(r.get("Games Played"))),
            "floor": floor, "ceiling": ceil,
            "spread": r.get("Spread") or "", "ou": r.get("O/U") or "",
            "team_total": r.get("Team Total") or "",
            "dvp_rank": r.get("DVP Rank") or "", "dvp_proj": r.get("DvP Projection") or "",
            "status": status, "source": src, "min_source": msrc,
            "actual_fp": act["fp"], "actual_min": act["min"],
            "actual_pts": act["pts"], "actual_reb": act["reb"], "actual_ast": act["ast"],
            "actual_pos": act["pos"],
        })

    valid = [x for x in matched if x["proj_fp"] > 0]
    dates = sorted({x["date"] for x in valid})
    games = {(x["date"], tuple(sorted((x["espn_team"], x["espn_opp"])))) for x in valid}

    print(f"=== CBB DFS Pre-Lock Projection Backtest ===")
    print(f"Commits scanned: {n_commits} | Pre-lock rows on logged dates: {len(matched) + len(unmatched_in_log_dates)} | Future skipped: {future_skipped}")
    print(f"Matched to box scores: {len(matched)} (proj>0: {len(valid)}) | Unmatched (DNP/scratch/miss): {len(unmatched_in_log_dates)}")
    out_unm = sum(1 for u in unmatched_in_log_dates if u["status"].upper() == "O")
    low_sal_unm = sum(1 for u in unmatched_in_log_dates if u["sal"] <= 3500 and u["status"].upper() != "O")
    high_proj_unm = [u for u in unmatched_in_log_dates if u["proj_fp"] >= 15 and u["status"].upper() != "O"]
    print(f"Unmatched breakdown: Status=O: {out_unm} | <=$3.5k bench/DNP: {low_sal_unm} | proj>=15 non-O: {len(high_proj_unm)}")
    if high_proj_unm:
        print("  Sample proj>=15 unmatched (check for name/team miss vs scratch):")
        for u in high_proj_unm[:10]:
            print(f"    {u['date']} {u['name']} ({u['team_dk']}->{u['espn_team']}) sal={u['sal']} proj={u['proj_fp']} src={u['src']}")
    print(f"Dates covered ({len(dates)}): {dates[0]} to {dates[-1]} | Unique games: {len(games)}")
    print("Note: Ownership actuals are not in the repo, so ownership calibration is skipped.")

    overall = calc_metrics([(x["proj_fp"], x["actual_fp"]) for x in valid])
    print("\n--- OVERALL FANTASY POINTS ---")
    print(fmt_metrics("ALL (proj>0)", overall))

    print("\n--- BY SALARY TIER ---")
    for tier in ("<$4.5k", "$4.5k-$5.9k", "$6.0k-$7.4k", "$7.5k+"):
        sub = [(x["proj_fp"], x["actual_fp"]) for x in valid if sal_tier(x["salary"]) == tier]
        print(fmt_metrics(tier, calc_metrics(sub)))

    print("\n--- BY POSITION ---")
    for pos in ("G", "F", "G/F", "OTHER"):
        if pos == "OTHER":
            sub = [(x["proj_fp"], x["actual_fp"]) for x in valid if x["pos"] not in ("G", "F", "G/F")]
        else:
            sub = [(x["proj_fp"], x["actual_fp"]) for x in valid if x["pos"] == pos]
        if sub:
            print(fmt_metrics(pos, calc_metrics(sub)))

    print("\n--- BY PROJECTION SOURCE ---")
    by_src = defaultdict(list)
    for x in valid:
        by_src[x["source"]].append((x["proj_fp"], x["actual_fp"]))
    for s, pairs in sorted(by_src.items(), key=lambda kv: -len(kv[1])):
        print(fmt_metrics(s, calc_metrics(pairs)))

    print("\n--- BY DATE ---")
    by_dt = defaultdict(list)
    for x in valid:
        by_dt[x["date"]].append((x["proj_fp"], x["actual_fp"]))
    for d in sorted(by_dt):
        print(fmt_metrics(d, calc_metrics(by_dt[d])))

    min_valid = [x for x in valid if x["proj_min"] > 0]
    print("\n--- MINUTES ACCURACY ---")
    print(fmt_metrics("ALL MINUTES", calc_metrics([(x["proj_min"], x["actual_min"]) for x in min_valid])))
    by_msrc = defaultdict(list)
    for x in min_valid:
        by_msrc[x["min_source"]].append((x["proj_min"], x["actual_min"]))
    for s, pairs in sorted(by_msrc.items(), key=lambda kv: -len(kv[1])):
        print(fmt_metrics("  " + s, calc_metrics(pairs)))

    fc_valid = [x for x in valid if x["ceiling"] > x["floor"]]
    if fc_valid:
        below = sum(1 for x in fc_valid if x["actual_fp"] < x["floor"])
        inside = sum(1 for x in fc_valid if x["floor"] <= x["actual_fp"] <= x["ceiling"])
        above = sum(1 for x in fc_valid if x["actual_fp"] > x["ceiling"])
        avg_w = sum(x["ceiling"] - x["floor"] for x in fc_valid) / len(fc_valid)
        print("\n--- FLOOR / CEILING CALIBRATION ---")
        print(f"ALL (n={len(fc_valid)}): below Floor={100*below/len(fc_valid):.1f}% | inside={100*inside/len(fc_valid):.1f}% | above Ceiling={100*above/len(fc_valid):.1f}% | avg width={avg_w:.2f}")
        for tier in ("<$4.5k", "$4.5k-$5.9k", "$6.0k-$7.4k", "$7.5k+"):
            sub = [x for x in fc_valid if sal_tier(x["salary"]) == tier]
            if not sub: continue
            b = sum(1 for x in sub if x["actual_fp"] < x["floor"])
            ins = sum(1 for x in sub if x["floor"] <= x["actual_fp"] <= x["ceiling"])
            a = sum(1 for x in sub if x["actual_fp"] > x["ceiling"])
            w = sum(x["ceiling"] - x["floor"] for x in sub) / len(sub)
            print(f"  {tier:<14} n={len(sub):4d}: below={100*b/len(sub):4.1f}% | inside={100*ins/len(sub):4.1f}% | above={100*a/len(sub):4.1f}% | width={w:5.2f}")

    if args.export_csv:
        out_path = os.path.join(REPO_ROOT, args.export_csv) if not os.path.isabs(args.export_csv) else args.export_csv
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        if valid:
            with open(out_path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(valid[0].keys()))
                w.writeheader()
                w.writerows(valid)
            print(f"\nExported {len(valid)} rows to {out_path}")

    if args.append_history and overall and fc_valid:
        hist_path = os.path.join(REPO_ROOT, args.append_history) if not os.path.isabs(args.append_history) else args.append_history
        os.makedirs(os.path.dirname(hist_path), exist_ok=True)
        min_m = calc_metrics([(x["proj_min"], x["actual_min"]) for x in min_valid])
        hdr = ["date", "n", "mae", "rmse", "bias", "corr", "min_mae", "inside_pct", "below_floor_pct", "above_ceil_pct"]
        existing = {}
        if os.path.exists(hist_path):
            with open(hist_path, encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    existing[r["date"]] = r
        # Compute per-date rows
        for d in sorted(by_dt):
            sub = [x for x in valid if x["date"] == d]
            m = calc_metrics([(x["proj_fp"], x["actual_fp"]) for x in sub])
            mm = calc_metrics([(x["proj_min"], x["actual_min"]) for x in sub if x["proj_min"] > 0])
            fc = [x for x in sub if x["ceiling"] > x["floor"]]
            ins = 100.0 * sum(1 for x in fc if x["floor"] <= x["actual_fp"] <= x["ceiling"]) / len(fc) if fc else 0.0
            blw = 100.0 * sum(1 for x in fc if x["actual_fp"] < x["floor"]) / len(fc) if fc else 0.0
            abv = 100.0 * sum(1 for x in fc if x["actual_fp"] > x["ceiling"]) / len(fc) if fc else 0.0
            existing[d] = {
                "date": d, "n": m["n"],
                "mae": round(m["mae"], 3), "rmse": round(m["rmse"], 3),
                "bias": round(m["bias"], 3), "corr": round(m["corr"], 4),
                "min_mae": round(mm["mae"], 3) if mm else "",
                "inside_pct": round(ins, 1), "below_floor_pct": round(blw, 1), "above_ceil_pct": round(abv, 1),
            }
        with open(hist_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=hdr)
            w.writeheader()
            for d in sorted(existing):
                w.writerow(existing[d])
        print(f"Updated accuracy history ({len(existing)} dates) at {hist_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
