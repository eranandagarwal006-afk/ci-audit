import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import embedded_audit as ea  # noqa: E402


def ids(findings):
    return {f.id: f for f in findings}


class TestLogChecks(unittest.TestCase):
    def test_sstate_high_miss_and_healthy(self):
        bad = ea.analyse_log(
            "Sstate summary: Wanted 2113 Local 75 Mirrors 0 "
            "Missed 2038 Current 0 (3% match, 0% complete)")
        self.assertEqual(ids(bad)["sstate-miss"].severity, "high")
        self.assertAlmostEqual(ids(bad)["sstate-miss"].metric, 96.5,
                               delta=0.1)
        good = ea.analyse_log(
            "Sstate summary: Wanted 1000 Local 970 Mirrors 20 "
            "Missed 10 Current 0 (99% match, 0% complete)")
        self.assertEqual(ids(good)["sstate-reuse"].severity, "info")

    def test_sstate_worst_line_wins(self):
        text = ("Sstate summary: Wanted 100 Local 99 Mirrors 0 Missed 1\n"
                "Sstate summary: Wanted 100 Local 10 Mirrors 0 Missed 90\n")
        self.assertEqual(ids(ea.analyse_log(text))["sstate-miss"]
                         .severity, "high")

    def test_ccache_old_and_new_formats(self):
        old = ea.analyse_log("cache hit (direct) 120\n"
                             "cache hit (preprocessed) 30\n"
                             "cache miss 850\n")
        self.assertEqual(ids(old)["ccache-hit-rate"].metric, 15.0)
        new = ea.analyse_log("Hits: 3214 / 3562 (90.23 %)\n"
                             "Misses: 348\n")
        self.assertEqual(ids(new)["ccache-hit-rate"].severity, "info")
        # Per-storage repeats must not double count.
        repeated = ea.analyse_log(
            "Hits: 50 / 100 (50.0 %)\nMisses: 50\n"
            "Local storage:\n  Hits: 50 / 100 (50.0 %)\n  Misses: 50\n")
        self.assertEqual(ids(repeated)["ccache-hit-rate"].metric, 50.0)

    def test_ccache_tiny_sample_not_judged(self):
        self.assertEqual(ea.analyse_log("cache miss 3\n"), [])
        disabled = ea.analyse_log("CCACHE_DISABLE=1\n")
        self.assertIn("ccache-disabled", ids(disabled))

    def test_parallelism_forms(self):
        for line in ('BB_NUMBER_THREADS = "2"',
                     'PARALLEL_MAKE = "-j 2"',
                     "BB_NUMBER_THREADS=1"):
            self.assertIn("low-parallelism",
                          ids(ea.analyse_log(line)), line)
        self.assertNotIn("low-parallelism", ids(ea.analyse_log(
            'BB_NUMBER_THREADS = "16"')))
        self.assertIn("serial-make",
                      ids(ea.analyse_log("+ make -j1 all")))

    def test_generic_ci_patterns(self):
        text = ("+ apt-get install -y foo\n"
                "Cache not found for input keys: abc\n"
                "fetch-depth: 0\n"
                "No space left on device\n")
        found = ids(ea.analyse_log(text))
        for expected in ("apt-install-in-ci", "ci-cache-miss",
                         "full-history-checkout", "disk-full"):
            self.assertIn(expected, found)
        self.assertEqual(found["disk-full"].severity, "high")

    def test_secrets_redacted_from_evidence(self):
        text = ("+ apt-get install -y foo token=supersecretvalue "
                "https://user:hunter2@example.com/x "
                "ghp_1234567890abcdefghijklmnopqrstuv\n")
        evidence = ids(ea.analyse_log(text))["apt-install-in-ci"].evidence
        for secret in ("supersecretvalue", "hunter2",
                       "ghp_1234567890abcdefghijklmnopqrstuv"):
            self.assertNotIn(secret, evidence)

    def test_many_compiles(self):
        text = "\n".join(
            f"NOTE: recipe pkg{i}-1.0-r0: task do_compile: Started"
            for i in range(30))
        self.assertEqual(ids(ea.analyse_log(text))["many-compiles"]
                         .metric, 30.0)

    def test_yaml_step_name_is_not_disk_full(self):
        # apache/nuttx build.yml has a "Free Disk Space" step; that
        # is a workflow definition, not a disk-full error.
        text = "- name: Free Disk Space (Ubuntu)\n  run: df -h\n"
        self.assertNotIn("disk-full", ids(ea.analyse_log(text)))

    def test_clean_log_no_findings(self):
        self.assertEqual(ea.analyse_log("build ok\nall tests passed\n"),
                         [])


class TestBuildstatsAndGraph(unittest.TestCase):
    def _buildstats(self, root):
        ts = Path(root) / "20270102120000"
        for recipe, task, elapsed in [
                ("linux-yocto-6.6-r0", "do_compile", 900.0),
                ("busybox-1.36-r0", "do_compile", 60.0),
                ("busybox-1.36-r0", "do_fetch", 5.0)]:
            d = ts / recipe
            d.mkdir(parents=True, exist_ok=True)
            (d / task).write_text(
                f"Event: TaskStarted\nElapsed time: {elapsed} seconds\n"
                "Status: PASSED\n")
        (ts / "build_stats").write_text("Elapsed time: 9999 seconds\n")
        return ts

    def test_buildstats_parent_and_timestamp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts = self._buildstats(tmp)
            for path in (ts, Path(tmp)):   # parent picks newest subdir
                stats = ea.analyse_buildstats(path)
                self.assertEqual(stats["tasks"], 3)
                self.assertEqual(stats["sum_task_elapsed_s"], 965.0)
                self.assertEqual(stats["top_tasks"][0]["recipe"],
                                 "linux-yocto-6.6-r0")
            findings = ea.buildstats_findings(stats)
            self.assertEqual(findings[0].id, "long-task")

    def test_buildstats_empty_is_error_not_fake_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ea.analyse_buildstats(Path(tmp))
            with self.assertRaises(ValueError):
                ea.analyse_buildstats(Path(tmp) / "missing")

    def test_task_depends_chain_and_cycle(self):
        graph = ea.analyse_task_depends(
            '"image.do_rootfs" -> "busybox.do_package"\n'
            '"busybox.do_package" -> "busybox.do_compile"\n'
            '"image.do_rootfs" -> "kernel.do_deploy"\n')
        self.assertEqual(graph["nodes"], 4)
        self.assertEqual(graph["longest_chain_tasks"], 3)
        self.assertFalse(graph["cycle_detected"])
        cyclic = ea.analyse_task_depends('"a" -> "b"\n"b" -> "a"\n')
        self.assertTrue(cyclic["cycle_detected"])
        with self.assertRaises(ValueError):
            ea.analyse_task_depends("digraph {}")


class TestCli(unittest.TestCase):
    def test_cli_example_and_fail_on(self):
        examples = Path(__file__).resolve().parent.parent / "examples"
        log = str(examples / "embedded-yocto.log")
        self.assertEqual(ea.main([log]), 0)
        self.assertEqual(ea.main([log, "--format", "json"]), 0)
        self.assertEqual(ea.main([log, "--format", "markdown"]), 0)
        self.assertEqual(ea.main([log, "--fail-on", "high"]), 1)
        self.assertEqual(ea.main(["/nonexistent.log"]), 2)

    def test_cli_empty_log_error(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".log", delete=False) as f:
            f.write("  \n")
            path = f.name
        self.assertEqual(ea.main([path]), 2)


if __name__ == "__main__":
    unittest.main()


class TestCriticProbes(unittest.TestCase):
    def test_redaction_shapes(self):
        secrets = ["Bearer abcdefghij1234567890",
                   "GITHUB_TOKEN=ghvalue123", "MY_SECRET=svalue123",
                   "AWS_SECRET_ACCESS_KEY=awsvalue123",
                   "curl --token tokvalue123 https://x",
                   "glpat-abcdefghijklmnopqrst",
                   "http://user:passvalue@example.com/x",
                   "eyJabcdefghij.klmnopqrst.uvwxyz123"]
        for secret in secrets:
            redacted = ea.redact(f"+ apt-get install -y foo {secret}")
            for token in ("abcdefghij1234567890", "ghvalue123",
                          "svalue123", "awsvalue123", "tokvalue123",
                          "glpat-abcdefghijklmnopqrst", "passvalue",
                          "eyJabcdefghij"):
                self.assertNotIn(token, redacted, secret)

    def test_setscene_restores_are_not_compiles(self):
        text = "\n".join(
            f"NOTE: recipe pkg{i}-1.0-r0: task do_compile_setscene: Started"
            for i in range(30))
        self.assertNotIn("many-compiles", ids(ea.analyse_log(text)))

    def test_config_last_assignment_wins(self):
        text = '# BB_NUMBER_THREADS = "2"\nBB_NUMBER_THREADS = "16"\n'
        self.assertNotIn("low-parallelism", ids(ea.analyse_log(text)))
        text = 'BB_NUMBER_THREADS = "16"\nBB_NUMBER_THREADS = "2"\n'
        self.assertIn("low-parallelism", ids(ea.analyse_log(text)))

    def test_ccache_not_disabled(self):
        self.assertNotIn("ccache-disabled",
                         ids(ea.analyse_log("ccache is not disabled\n")))

    def test_sstate_tiny_denominator_not_high(self):
        finding = ids(ea.analyse_log(
            "Sstate summary: Wanted 10 Local 1 Mirrors 0 Missed 9"))[
            "sstate-miss"]
        self.assertEqual(finding.severity, "low")

    def test_buildstats_parent_does_not_merge_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            for ts_name, elapsed in (("20270101000000", 100.0),
                                     ("20270102000000", 50.0)):
                d = Path(tmp) / ts_name / "busybox-1.36-r0"
                d.mkdir(parents=True)
                (d / "do_compile").write_text(
                    f"Elapsed time: {elapsed} seconds\n")
            stats = ea.analyse_buildstats(Path(tmp))
            self.assertEqual(stats["tasks"], 1)          # newest only
            self.assertEqual(stats["sum_task_elapsed_s"], 50.0)

    def test_task_depends_deep_chain_no_recursion_crash(self):
        n = 3000
        text = "\n".join(f'"t{i}" -> "t{i + 1}"' for i in range(n))
        graph = ea.analyse_task_depends(text)
        self.assertEqual(graph["longest_chain_tasks"], n + 1)
        cyclic = ea.analyse_task_depends('"a" -> "b"\n"b" -> "a"\n')
        self.assertIsNone(cyclic["longest_chain_tasks"])
