# Real-code proof, 2 Jan 2027 (controlled test)

Removing a serial build cap (`-j1` -> `-j4`) on real embedded code,
same commit, same 4-core machine, clean build dir every run, CMake
configure included both sides, before/after interleaved, 5 successful
runs per side. Verified by `ci_verify.py --fail-if-not-proven`
(>=5 runs/side, >=10% median saving, noise + failure guards): exit 0.

| Repo (commit) | Before median | After median | Saving | Runs | Verdict |
|---|---:|---:|---:|---|---|
| lvgl/lvgl `fa683383` | 119.8s | 87.7s | -32.1s (-26.8%) | 5/5 | PROVEN_SAVING |
| Mbed-TLS/mbedtls `597f3930` | 29.6s | 22.0s | -7.5s (-25.4%) | 5/5 | PROVEN_SAVING |

Raw runs (seconds): LVGL before 119.64, 119.79, 118.67, 120.55, 124.67;
after 87.84, 87.05, 86.43, 87.71, 88.15. mbedTLS before 31.12, 29.47,
29.33, 29.56, 29.68; after 22.04, 21.56, 22.70, 23.19, 21.85.

Honest limit: this proves the fix + verifier on real code in a
controlled local pipeline. It does NOT prove upstream LVGL/mbedTLS CI
is thread-capped today; mature pipelines already parallelise. Claim:
"when a build is thread-capped, removing the cap saved ~26% here, and
ci-audit verify proves it from before/after timings."
