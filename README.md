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
yocto-image-build                4      1465     2980    25%  SLOW: cache / parallelise / split; VARIABLE: ...; FLAKY: ...
unit-tests                       4       250      900    25%  VARIABLE: ...; FLAKY: ...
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
