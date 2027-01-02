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


def test_cancelled_and_skipped_are_not_failures():
    rows = [
        {"job": "build", "duration_s": "100", "status": "success"},
        {"job": "build", "duration_s": "110", "status": "success"},
        {"job": "build", "duration_s": "5", "status": "cancelled"},
        {"job": "build", "duration_s": "5", "status": "Canceled"},
        {"job": "build", "duration_s": "0", "status": "skipped"},
    ]
    (r,) = ci_audit.analyse(rows, cost_per_hour=3600)
    assert r.runs == 2 and r.excluded_runs == 3
    assert r.fail_pct == 0.0 and r.verdicts == ["ok"]
    assert r.median_s == 105  # partial cancelled durations excluded
    assert r.total_s == 220 and r.cost == 220  # runner time still counted
    assert "excl" in ci_audit.render_text([r])
    assert "Excluded" in ci_audit.render_markdown([r])


def test_unknown_status_rejected_not_counted_as_failure():
    for bad in ("timed_out", "sucess", ""):
        try:
            ci_audit.analyse(
                [{"job": "b", "duration_s": "1", "status": bad}])
        except ValueError:
            pass
        else:
            raise AssertionError(f"status {bad!r} not rejected")


def test_only_cancelled_rows_no_report():
    rows = [{"job": "b", "duration_s": "5", "status": "cancelled"}]
    assert ci_audit.analyse(rows) == []


def _row(job, status, commit=None, duration="100"):
    row = {"job": job, "duration_s": duration, "status": status}
    if commit is not None:
        row["commit_sha"] = commit
    return row


def test_same_commit_pass_and_fail_is_flaky():
    rows = [_row("t", "success", "aaa111"), _row("t", "failure", "AAA111"),
            _row("t", "success", "bbb222"), _row("t", "success", "ccc333")]
    (r,) = ci_audit.analyse(rows)
    assert r.commits == 3 and r.flaky_commits == 1  # SHA case-insensitive
    assert any(v.startswith("FLAKY: same commit") for v in r.verdicts)
    assert "flaky_c" in ci_audit.render_text([r])
    assert "Flaky commits" in ci_audit.render_markdown([r])


def test_distinct_commit_failures_are_not_flaky():
    rows = [_row("t", "failure", "aaa111"), _row("t", "failure", "bbb222"),
            _row("t", "success", "ccc333"), _row("t", "success", "ddd444")]
    (r,) = ci_audit.analyse(rows)
    assert r.fail_pct == 50.0 and r.flaky_commits == 0
    assert not any(v.startswith("FLAKY") for v in r.verdicts)
    assert any(v.startswith("FAILING") for v in r.verdicts)


def test_no_commit_column_keeps_old_flaky_rule():
    (r,) = ci_audit.analyse([_row("t", "failure"), _row("t", "success")])
    assert r.commits is None and r.flaky_commits is None
    assert any(v.startswith("FLAKY") for v in r.verdicts)
    assert "commits" not in ci_audit.render_text([r]).splitlines()[0]


def test_cancelled_same_commit_is_not_flake_evidence():
    rows = [_row("t", "success", "aaa111"), _row("t", "cancelled", "aaa111"),
            _row("t", "success", "bbb222")]
    (r,) = ci_audit.analyse(rows)
    assert r.commits == 2 and r.flaky_commits == 0 and r.verdicts == ["ok"]


def test_commit_aliases_and_blank_commit_ignored():
    rows = [{"job": "t", "duration_s": "1", "status": "success",
             "sha": "aaa111"},
            {"job": "t", "duration_s": "1", "status": "failure",
             "commit": "aaa111"},
            _row("t", "success", "  ")]
    (r,) = ci_audit.analyse(rows)
    assert r.commits == 1 and r.flaky_commits == 1


# --- GitHub Actions export -------------------------------------------------

import github_actions_export as gha  # noqa: E402


def _job(name="build", conclusion="success", status="completed",
         started="2027-01-01T10:00:00Z", completed="2027-01-01T10:02:30Z",
         sha="abc123"):
    return {"name": name, "status": status, "conclusion": conclusion,
            "started_at": started, "completed_at": completed,
            "head_sha": sha}


def test_gha_job_mapping_and_duration():
    assert gha.job_to_row(_job()) == {
        "job": "build", "duration_s": "150", "status": "success",
        "commit_sha": "abc123"}
    assert gha.job_to_row(_job(conclusion="timed_out"))["status"] == "failure"
    assert gha.job_to_row(_job(conclusion="cancelled"))["status"] == "cancelled"
    assert gha.job_to_row(_job(conclusion="neutral")) is None
    assert gha.job_to_row(_job(status="in_progress", conclusion=None)) is None
    assert gha.job_to_row(_job(started=None)) is None  # verdict, no timing
    skipped = gha.job_to_row(_job(conclusion="skipped", started=None,
                                  completed=None))
    assert skipped["duration_s"] == "0" and skipped["status"] == "skipped"


def test_gha_payload_shapes_and_csv_round_trip():
    import io
    payloads = [{"jobs": [_job(), _job(name="test", conclusion="failure")]},
                _job(name="lint")]
    rows = gha.jobs_to_rows(payloads)
    assert [r["job"] for r in rows] == ["build", "test", "lint"]
    out = io.StringIO()
    gha.write_csv(rows, out)
    assert out.getvalue().splitlines()[0] == \
        "job,duration_s,status,commit_sha"
    # exported CSV feeds straight back into ci-audit, commit included
    import csv as _csv
    reports = ci_audit.analyse(list(_csv.DictReader(
        io.StringIO(out.getvalue()))))
    assert {r.job for r in reports} == {"build", "test", "lint"}
    assert all(r.commits == 1 for r in reports)


def test_gha_from_json_cli(tmp_path=None):
    import json as _json, os, tempfile
    with tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False) as f:
        _json.dump({"jobs": [_job()]}, f)
        path = f.name
    out_path = path + ".csv"
    try:
        assert gha.main(["--from-json", path, "--output", out_path]) == 0
        assert "build,150,success,abc123" in open(out_path).read()
        assert gha.main(["--from-json", "/nonexistent.json"]) == 2
    finally:
        os.unlink(path)
        if os.path.exists(out_path):
            os.unlink(out_path)


def test_partial_commit_coverage_does_not_claim_distinct():
    rows = [_row("t", "failure", "aaa111"), _row("t", "failure"),
            _row("t", "success", "bbb222"), _row("t", "success")]
    (r,) = ci_audit.analyse(rows)
    verdict = " ".join(r.verdicts)
    assert "2 of 4 runs carry commit_sha" in verdict
    assert "distinct commits" not in verdict


def test_gha_fetch_includes_every_attempt(monkeypatch=None):
    calls = []

    def fake_get(path, token):
        calls.append(path)
        if "/actions/runs?" in path:
            if "page=1" in path:
                return {"workflow_runs": [{"id": 7, "run_attempt": 2}]}
            return {"workflow_runs": []}
        if "/attempts/1/jobs" in path:
            return {"jobs": [_job(conclusion="failure")]}
        if "/attempts/2/jobs" in path:
            return {"jobs": [_job(conclusion="success")]}
        raise AssertionError(path)

    original = gha._api_get
    gha._api_get = fake_get
    try:
        rows = gha.fetch_rows("owner/repo", 10, token=None)
    finally:
        gha._api_get = original
    assert [r["status"] for r in rows] == ["failure", "success"]
    # same commit, fail then pass on rerun -> ci-audit calls it flaky
    (r,) = ci_audit.analyse(rows)
    assert r.flaky_commits == 1
    assert any("/attempts/1/jobs" in c for c in calls)


def test_failed_runs_do_not_skew_median_or_p90():
    # r/cicd feedback: a 15-minute job dying after 20s must not look fast.
    rows = [
        {"job": "build", "duration_s": "900", "status": "success"},
        {"job": "build", "duration_s": "920", "status": "success"},
        {"job": "build", "duration_s": "20", "status": "failure"},
        {"job": "build", "duration_s": "20", "status": "failure"},
        {"job": "build", "duration_s": "20", "status": "failure"},
    ]
    (r,) = ci_audit.analyse(rows, cost_per_hour=3600)
    assert r.runs == 5 and r.successful_runs == 2
    assert r.median_s == 910 and r.p90_s == 920
    assert r.fail_pct == 60.0
    assert r.total_s == 1880 and abs(r.cost - 1880) < 0.01  # failure time still costs
    assert any(v.startswith("SLOW") for v in r.verdicts)


def test_all_failed_job_has_no_invented_median():
    rows = [{"job": "build", "duration_s": "20", "status": "failure"}] * 3
    (r,) = ci_audit.analyse(rows)
    assert r.runs == 3 and r.successful_runs == 0
    assert r.median_s == 0.0 and r.p90_s == 0.0 and r.fail_pct == 100.0
    assert not any(v.startswith(("SLOW", "VARIABLE")) for v in r.verdicts)


def test_markdown_escapes_pipe_and_newline_in_job_name():
    rows = [{"job": "build|test\nlinux", "duration_s": "10",
             "status": "success"}]
    md = ci_audit.render_markdown(ci_audit.analyse(rows))
    lines = md.splitlines()
    assert len(lines) == 3  # header, separator, one data row
    assert "build\\|test linux" in lines[2]


def test_bom_and_spaced_headers_csv_accepted():
    import os, tempfile
    with tempfile.NamedTemporaryFile(
            "wb", suffix=".csv", delete=False) as f:
        f.write(b"\xef\xbb\xbfjob, duration_s, status\n"
                b"build,100,success\nbuild,120,success\n")
        path = f.name
    try:
        assert ci_audit.main([path]) == 0
    finally:
        os.unlink(path)


def load_tests(loader, tests, pattern):
    """Expose the pytest-style functions above to unittest discovery,
    so `python3 -m unittest discover -s tests` runs everything."""
    import unittest
    suite = unittest.TestSuite()
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            suite.addTest(unittest.FunctionTestCase(fn, description=name))
    return suite
