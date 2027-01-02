import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ci_verify  # noqa: E402


def rows(job, durations, status="success"):
    return [{"job": job, "duration_s": str(d), "status": status}
            for d in durations]


BEFORE = rows("yocto", [1480, 1500, 1520, 1490, 1510, 1505, 1495, 1500])
AFTER = rows("yocto", [1040, 1060, 1050, 1030, 1070, 1055, 1045, 1050])


class TestVerify(unittest.TestCase):
    def test_proven_saving(self):
        r = ci_verify.compare(BEFORE, AFTER)
        self.assertEqual(r["overall_verdict"], "PROVEN_SAVING")
        (job,) = r["jobs"]
        self.assertEqual(job.verdict, "PROVEN_SAVING")
        self.assertAlmostEqual(job.median_saving_pct, 30.0, delta=1.0)

    def test_one_fast_run_proves_nothing(self):
        r = ci_verify.compare(BEFORE, rows("yocto", [100]))
        self.assertEqual(r["jobs"][0].verdict, "INCONCLUSIVE")
        self.assertEqual(r["overall_verdict"], "INCONCLUSIVE")

    def test_no_saving(self):
        r = ci_verify.compare(BEFORE, rows(
            "yocto", [1490, 1510, 1500, 1505, 1495, 1500, 1510, 1490]))
        self.assertEqual(r["overall_verdict"], "NO_SAVING")

    def test_regression(self):
        r = ci_verify.compare(AFTER, BEFORE)
        self.assertEqual(r["overall_verdict"], "REGRESSION")

    def test_faster_but_failing_more_is_not_proven(self):
        after = AFTER + rows("yocto", [20, 20, 20], status="failure")
        r = ci_verify.compare(BEFORE, after)
        self.assertNotEqual(r["jobs"][0].verdict, "PROVEN_SAVING")
        self.assertNotEqual(r["overall_verdict"], "PROVEN_SAVING")
        self.assertTrue(any("failing more" in reason
                            for reason in r["jobs"][0].reasons))

    def test_cancelled_excluded_from_median_and_fail_pct(self):
        after = AFTER + rows("yocto", [5, 5], status="cancelled")
        r = ci_verify.compare(BEFORE, after)
        job = r["jobs"][0]
        self.assertEqual(job.after.excluded_runs, 2)
        self.assertEqual(job.after.fail_pct, 0.0)
        self.assertEqual(job.verdict, "PROVEN_SAVING")

    def test_unmatched_jobs_excluded_not_claimed(self):
        before = BEFORE + rows("deleted-job", [5000] * 8)
        after = AFTER + rows("new-job", [10] * 8)
        r = ci_verify.compare(before, after)
        self.assertEqual(r["only_before"], ["deleted-job"])
        self.assertEqual(r["only_after"], ["new-job"])
        self.assertEqual(r["matched_jobs"], ["yocto"])
        self.assertEqual(r["overall_verdict"], "PROVEN_SAVING")

    def test_no_matched_jobs_inconclusive(self):
        r = ci_verify.compare(BEFORE, rows("other", [1] * 8))
        self.assertEqual(r["overall_verdict"], "INCONCLUSIVE")

    def test_noisy_small_saving_inconclusive_or_likely_never_proven(self):
        before = rows("j", [100, 300, 120, 280, 110, 290, 130, 270])
        after = rows("j", [90, 270, 110, 250, 100, 260, 120, 240])
        r = ci_verify.compare(before, after)
        self.assertNotEqual(r["jobs"][0].verdict, "PROVEN_SAVING")

    def test_unknown_status_and_bad_duration_rejected(self):
        with self.assertRaises(ValueError):
            ci_verify.compare(rows("j", [1], status="timed_out"), AFTER)
        with self.assertRaises(ValueError):
            ci_verify.compare(rows("j", [-5]), AFTER)
        with self.assertRaises(ValueError):
            ci_verify.compare(rows("j", ["nan"]), AFTER)

    def test_zero_before_median_no_percentage(self):
        r = ci_verify.compare(rows("j", [0] * 8), rows("j", [0] * 8))
        self.assertIsNone(r["jobs"][0].median_saving_pct)
        self.assertEqual(r["overall_verdict"], "INCONCLUSIVE")

    def test_constant_durations_effect_is_inf_and_json_valid(self):
        r = ci_verify.compare(rows("j", [1000] * 8), rows("j", [700] * 8))
        self.assertEqual(r["jobs"][0].verdict, "PROVEN_SAVING")
        # CLI JSON must parse with a strict parser (no Infinity).
        import io, os, tempfile
        from contextlib import redirect_stdout
        paths = []
        for data in ([1000] * 8, [700] * 8):
            f = tempfile.NamedTemporaryFile(
                "w", suffix=".csv", delete=False)
            f.write("job,duration_s,status\n")
            f.writelines(f"j,{d},success\n" for d in data)
            f.close(); paths.append(f.name)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ci_verify.main([*paths, "--format", "json",
                                     "--fail-if-not-proven"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["jobs"][0]["effect_se"], "inf")
        finally:
            for p in paths:
                os.unlink(p)

    def test_fail_if_not_proven_exit_code_and_bad_input(self):
        examples = Path(__file__).resolve().parent.parent / "examples"
        self.assertEqual(ci_verify.main(
            [str(examples / "before.csv"), str(examples / "after.csv"),
             "--fail-if-not-proven"]), 0)
        self.assertEqual(ci_verify.main(
            [str(examples / "after.csv"), str(examples / "before.csv"),
             "--fail-if-not-proven"]), 1)
        self.assertEqual(ci_verify.main(["/nonexistent.csv",
                                         str(examples / "after.csv")]), 2)

    def test_cost_estimate_labelled(self):
        r = ci_verify.compare(BEFORE, AFTER, cost_per_hour=3600)
        # ~450s median saving at 3600/hour ~= 450 currency units/run.
        self.assertAlmostEqual(r["estimated_cost_saving_per_run"],
                               450, delta=15)
        self.assertIn("estimate", ci_verify.render_text(r).lower())
        with self.assertRaises(ValueError):
            ci_verify.compare(BEFORE, AFTER, cost_per_hour=-1)

    def test_markdown_escapes_job_name(self):
        r = ci_verify.compare(rows("a|b\nc", [1000] * 8),
                              rows("a|b\nc", [700] * 8))
        md = ci_verify.render_markdown(r)
        self.assertIn("a\\|b c", md)


if __name__ == "__main__":
    unittest.main()


class TestCriticProbes(unittest.TestCase):
    """Probes from the independent critic pass, 2 Jan 2027."""

    def test_many_cancelled_cannot_manufacture_proven(self):
        after = rows("j", [700] * 8) + rows("j", [999] * 100, "cancelled")
        r = ci_verify.compare(rows("j", [1000] * 8), after)
        self.assertNotEqual(r["overall_verdict"], "PROVEN_SAVING")
        self.assertIn("excluded 0 -> 100", ci_verify.render_text(r))

    def test_zero_iqr_wild_tails_not_inf_proven(self):
        before = rows("j", [100] + [1000] * 6 + [5000])
        after = rows("j", [10] + [700] * 6 + [4000])
        r = ci_verify.compare(before, after)
        self.assertNotEqual(r["jobs"][0].effect_se, float("inf"))

    def test_thin_job_supplying_saving_blocks_overall_proven(self):
        before = rows("main", [1000] * 8) + rows("thin", [100, 100])
        after = rows("main", [920] * 8) + rows("thin", [0, 0])
        r = ci_verify.compare(before, after)
        self.assertNotEqual(r["overall_verdict"], "PROVEN_SAVING")

    def test_nan_fail_guard_rejected(self):
        with self.assertRaises(ValueError):
            ci_verify.compare(BEFORE, AFTER,
                              max_fail_increase_pp=float("nan"))

    def test_min_runs_one_still_inconclusive(self):
        r = ci_verify.compare(rows("j", [1000]), rows("j", [100]),
                              min_runs=1)
        self.assertEqual(r["overall_verdict"], "INCONCLUSIVE")

    def test_zero_after_median_is_data_error_not_saving(self):
        r = ci_verify.compare(rows("j", [1000] * 8), rows("j", [0] * 8))
        self.assertEqual(r["jobs"][0].verdict, "INCONCLUSIVE")

    def test_short_row_is_input_error(self):
        with self.assertRaises(ValueError):
            ci_verify.compare(
                [{"job": "j", "duration_s": "1", "status": None}], AFTER)
