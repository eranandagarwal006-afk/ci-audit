# Changelog
## 0.1.0 — unreleased
- Rank jobs by median duration; flag SLOW / VARIABLE / FLAKY.
- Text, Markdown and JSON output; configurable thresholds.
- `--cost-per-hour RATE` cost column (text/Markdown/JSON); rejects
  negative/non-finite rates and durations with a clear error.
