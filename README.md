# ci-audit

Find the slow, variable and flaky jobs eating your CI budget — from a
simple timings export. No account, no network, no credentials; Python
standard library only.

Embedded and firmware teams often discover their image build takes
25 minutes only when a release is due. `ci-audit` turns the job history
you already have into a ranked hit-list: which job to cache, which to
parallelise, which to quarantine.

## Quick start

```bash
python3 ci_audit.py examples/sample-timings.csv
```

```
job                           runs  median_s    p90_s  fail%  verdict
yocto-image-build                4      1420     1510    25%  SLOW: cache / parallelise / split; FLAKY: ...
unit-tests                       4       240      900    25%  VARIABLE: ...; FLAKY: ...
lint                             3        95      102     0%  ok

Total CI time in sample: 2.6 runner-hours. Top job share: 79%
```

## Input format

CSV with three columns — export or script this from GitHub Actions,
GitLab CI, Jenkins, or any runner:

```csv
job,duration_s,status
yocto-image-build,1420,success
unit-tests,240,failure
```

`status` is one of `success`, `failure`, `cancelled`, `canceled`,
`skipped`. Cancelled/skipped runs gave no verdict on the code, so they
are **not** counted as failures and their partial durations are left
out of median/p90 — otherwise `cancel-in-progress` alone can make a
healthy job look FLAKY. They are reported as `excluded_runs` (an
`excl`/`Excluded` column appears when any exist) and their runner time
still counts toward totals and `--cost-per-hour` cost. Any other
status is rejected with a clear error rather than silently miscounted;
map e.g. `timed_out` to `failure` in your export. Median/p90 use
**successful runs only** (`successful_runs` in JSON): a job that
normally takes 15 minutes but dies after 20 seconds has not shown its
normal duration, and counting those early failures would hide a slow
job. Failed runs still count in `runs`, failure %, totals and cost.

### Optional `commit_sha` column: flakes vs real regressions

Add a fourth column, `commit_sha` (aliases `commit`, `sha`), and
ci-audit separates true flakes from real breakage:

```csv
job,duration_s,status,commit_sha
unit-tests,240,success,aaa111
unit-tests,260,failure,aaa111
unit-tests,235,success,bbb222
```

- A commit that **both passed and failed** is proof of
  nondeterminism → `FLAKY: same commit passed and failed (1 of 2
  commits)`, with `commits`/`flaky_c` columns in text output
  (`Commits`/`Flaky commits` in Markdown, `commits`/`flaky_commits`
  in JSON).
- Failures spread over **distinct commits** with no same-commit
  pass/fail → `FAILING: ... likely real regressions, not flakes` —
  quarantining that job would silence a working alarm.
- Cancelled/skipped rows never count as flake evidence. Without the
  column, the old rule applies unchanged (failure % above
  `--flaky-pct` → `FLAKY`). Partial commit coverage is reported as
  such instead of claiming "distinct commits".

### GitHub Actions export

`github_actions_export.py` (standard library only) writes the CSV
above, `commit_sha` included, from the GitHub API — every attempt of
each run, so a fail-then-pass rerun shows up as flake evidence:

```bash
python3 github_actions_export.py --repo owner/repo --limit 50 > timings.csv
python3 ci_audit.py timings.csv
```

Public repos need no token; for private repos set `GITHUB_TOKEN`
(or `GH_TOKEN`) to a fine-grained token with read-only Actions
access — it is read from the environment, never an argument, and
never printed. Job duration is `completed_at - started_at`;
`timed_out`/`startup_failure` count as failure, `neutral`/`stale`/
`action_required` and unfinished jobs are omitted.

Offline alternative, no network or token — convert JSON you saved
yourself (`{"jobs": [...]}` or a list of such payloads):

```bash
gh api repos/owner/repo/actions/runs/123/jobs > jobs.json
python3 github_actions_export.py --from-json jobs.json > timings.csv
```

## Options

```bash
python3 ci_audit.py timings.csv --format markdown   # paste into a report/PR
python3 ci_audit.py timings.csv --format json       # feed dashboards
python3 ci_audit.py timings.csv --slow-seconds 900 --flaky-pct 5
python3 ci_audit.py timings.csv --cost-per-hour 60   # adds a cost column
```

With `--cost-per-hour RATE` (your runner cost per hour, any currency),
each job also shows `cost = total_s / 3600 × RATE`, in text, Markdown
and JSON output. Example on the sample at rate 60: yocto-image-build
121.67, unit-tests 27.25, lint 4.75, total 153.67.

| Flag | Default | Meaning |
|---|---:|---|
| `--slow-seconds` | 600 | Median duration above this → `SLOW` |
| `--variable-ratio` | 1.8 | p90 ÷ median above this → `VARIABLE` |
| `--flaky-pct` | 10 | Failure % above this → `FLAKY` |

## What to do with the verdicts

- **SLOW** — add or fix build cache (sstate/ccache), split the job, or
  move it off the critical path.
- **VARIABLE** — usually cache misses or overloaded runners; check cache
  hit rate before buying bigger runners.
- **FLAKY** — quarantine the job so it stops blocking merges, then
  root-cause with a fixed seed / isolated rerun.

## Tests

```bash
python3 -m pytest tests/ -q     # or run the test functions directly
```

## Licence

MIT — see [LICENSE](LICENSE). Original code, written independently;
contains no employer code, data or references.
