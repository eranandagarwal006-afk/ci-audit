import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ci_audit  # noqa: E402

ROWS = [
    {"job": "yocto-image-build", "duration_s": "1420", "status": "success"},
    {"job": "yocto-image-build", "duration_s": "1510", "status": "success"},
    {"job": "yocto-image-build", "duration_s": "2980", "status": "failure"},
    {"job": "yocto-image-build", "duration_s": "1390", "status": "success"},
    {"job": "lint", "duration_s": "95", "status": "success"},
    {"job": "lint", "duration_s": "88", "status": "success"},
    {"job": "lint", "duration_s": "102", "status": "success"},
]


def test_slowest_first_and_flags():
    reports = ci_audit.analyse(ROWS)
    assert reports[0].job == "yocto-image-build"
    assert any(v.startswith("SLOW") for v in reports[0].verdicts)
    assert any(v.startswith("FLAKY") for v in reports[0].verdicts)  # 25% fail
    assert reports[-1].verdicts == ["ok"]


def test_thresholds_configurable():
    reports = ci_audit.analyse(ROWS, slow_seconds=5000, flaky_pct=50)
    assert reports[0].verdicts == ["ok"] or all(
        not v.startswith(("SLOW", "FLAKY")) for v in reports[0].verdicts)


def test_percentile_nearest_rank():
    assert ci_audit.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90) == 9
    assert ci_audit.percentile([], 90) == 0.0


def test_renderers():
    reports = ci_audit.analyse(ROWS)
    assert "yocto-image-build" in ci_audit.render_text(reports)
    assert ci_audit.render_markdown(reports).startswith("| Job |")
    data = json.loads(json.dumps([r.__dict__ for r in reports]))
    assert data[0]["runs"] == 4


def test_cli_on_sample(tmp_path=None):
    sample = Path(__file__).resolve().parent.parent / "examples" / "sample-timings.csv"
    assert ci_audit.main([str(sample)]) == 0
    assert ci_audit.main([str(sample), "--format", "json"]) == 0
    assert ci_audit.main(["/nonexistent.csv"]) == 2


def test_negative_duration_rejected():
    try:
        ci_audit.analyse([{"job": "b", "duration_s": "-5", "status": "success"}])
    except ValueError:
        return
    raise AssertionError("negative duration not rejected")


def test_header_only_csv_clear_error(tmp_path=None):
    import tempfile, os
    with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
        f.write("job,duration_s,status\n")
        path = f.name
    try:
        assert ci_audit.main([path]) == 2
    finally:
        os.unlink(path)


def test_cost_report():
    reports = ci_audit.analyse(ROWS, cost_per_hour=60)
    # yocto total 7300s -> 7300/3600*60 = 121.67
    assert abs(reports[0].cost - 121.6667) < 0.01
    assert "cost" in ci_audit.render_text(reports)
    assert "121.67" in ci_audit.render_markdown(reports)
    plain = ci_audit.analyse(ROWS)
    assert plain[0].cost is None
    assert "cost" not in ci_audit.render_text(plain).splitlines()[0]


def test_bad_cost_and_nonfinite_duration_rejected():
    for bad in (-1, float("nan"), float("inf")):
        try:
            ci_audit.analyse(ROWS, cost_per_hour=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"cost_per_hour={bad} not rejected")
    for bad in ("nan", "inf", "-inf"):
        try:
            ci_audit.analyse(
                [{"job": "b", "duration_s": bad, "status": "success"}])
        except ValueError:
            pass
        else:
            raise AssertionError(f"duration {bad} not rejected")
