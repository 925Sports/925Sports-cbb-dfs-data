# Contest ownership imports

Drop DraftKings contest-standings exports here. The ingest script reads CSV files and ZIP files that contain a CSV.

## Download from DraftKings

1. Sign in to DraftKings on a desktop browser.
2. Open a completed college basketball contest (My Contests, then the contest, or the contest GameCenter standings).
3. Use Export / Download CSV for the contest standings. The file is usually named like `contest-standings-<contest id>.csv`.
4. Keep the export as CSV, or leave it zipped. Do not edit the columns.

The player ownership block has these columns: `Player`, `Roster Position`, `%Drafted`, `FPTS`.

## Name the file

Include the slate date and, when you know it, the slate type:

- `2026-12-31_classic.csv`
- `2026-12-31_showdown.csv`
- `2026-12-31_classic.zip`

The date is required for reliable mapping when the same player appears on more than one date. `classic` or `showdown` in the name keeps a contest from being matched to the other slate type.

## Upload

On GitHub, open this repository, open the `contests` folder, choose Add file, then Upload files, and commit to `main`.

A push that changes `contests/` runs the ownership ingest workflow. It writes `backtest/ownership_actuals.csv`. If the ingest fails, the workflow logs a warning and does not fail the rest of CI.

You can also run it locally:

```bash
python3 ingest_contests.py
python3 backtest/backtest_ownership.py
```

Use `python3 ingest_contests.py --no-linestar` to build actuals only from files in this folder.
