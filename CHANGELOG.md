# Changelog
## 0.1.0 — unreleased
- Edge cases: Excel BOM / spaced CSV headers accepted; job names with
  `|` or newlines no longer corrupt Markdown output. (26 tests)
- Median/p90 now use successful runs only, so early failures cannot
  hide a slow job; failures still count in runs, fail %, totals and
  cost, and JSON reports `successful_runs`.
- Optional `commit_sha` column (aliases `commit`, `sha`): a commit
  that both passed and failed is FLAKY; failures on distinct commits
  are FAILING (likely real regressions). `commits`/`flaky_commits`
  in text/Markdown/JSON when present; old CSVs unchanged.
- `github_actions_export.py`: GitHub Actions jobs (every attempt) to
  ci-audit CSV via API (`GITHUB_TOKEN` env) or offline `--from-json`.
- Cancelled/canceled/skipped runs no longer count as failures or skew
  median/p90; reported as `excluded_runs`, runner time still in
  totals/cost. Unknown statuses are rejected with a clear error.
- Rank jobs by median duration; flag SLOW / VARIABLE / FLAKY.
- Text, Markdown and JSON output; configurable thresholds.
- `--cost-per-hour RATE` cost column (text/Markdown/JSON); rejects
  negative/non-finite rates and durations with a clear error.
