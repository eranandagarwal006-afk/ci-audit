import sys, unittest
sys.path.insert(0, "tests/..")
from parallel_plan import analyse

def wf(jobs): return {"jobs": jobs}

class T(unittest.TestCase):
    def test_false_dep_proven_and_saving(self):
        # Not lint->test: a cheap lint gate before tests is LIKELY
        # intentional fast-fail (see TestFastFailGate).
        r = analyse(wf({"docs": {"steps": []},
                        "test": {"needs": "docs", "steps": []}}),
                    {"docs": 180, "test": 600})
        self.assertEqual(r["before"], 780); self.assertEqual(r["after"], 600)
        self.assertEqual(r["edges"][0]["verdict"], "PROVEN")
    def test_artifact_flow_real(self):
        r = analyse(wf({
            "build": {"steps": [{"uses": "actions/upload-artifact@v4",
                                 "with": {"name": "dist"}}]},
            "deploy": {"needs": "build", "steps": [
                {"uses": "actions/download-artifact@v4",
                 "with": {"name": "dist"}}]}}))
        self.assertEqual(r["edges"][0]["verdict"], "REAL")
        self.assertEqual(r["saving"], 0)
    def test_outputs_real(self):
        r = analyse(wf({"a": {"outputs": {"x": "1"}},
                        "b": {"needs": "a", "steps": [
                            {"run": "echo ${{ needs.a.outputs.x }}"}]}}))
        self.assertEqual(r["edges"][0]["verdict"], "REAL")
    def test_cycle_rejected(self):
        with self.assertRaises(ValueError):
            analyse(wf({"a": {"needs": "b"}, "b": {"needs": "a"}}))
    def test_matrix_likely_not_removed(self):
        r = analyse(wf({"a": {"strategy": {"matrix": {"os": ["u"]}}},
                        "b": {"needs": "a"}}))
        self.assertEqual(r["edges"][0]["verdict"], "LIKELY")
        self.assertEqual(r["saving"], 0)
    def test_unknown_needs(self):
        r = analyse(wf({"b": {"needs": "ghost"}}))
        self.assertEqual(r["edges"][0]["verdict"], "UNKNOWN")
    def test_parallel_already_no_saving(self):
        r = analyse(wf({"a": {}, "b": {}, "c": {"needs": ["a", "b"],
                        "steps": [{"run": "echo ${{ needs.a.result }} ${{ needs.b.result }}"}]}}),
                    {"a": 100, "b": 300, "c": 50})
        self.assertEqual(r["before"], 350)

if __name__ == "__main__":
    unittest.main()

class TestFastFailGate(unittest.TestCase):
    def test_quick_before_exhaustive_is_likely_not_proven(self):
        # raspberrypi/pico-sdk multi-gcc.yml, found in many-repos
        # validation: quick -> exhaustive is an intentional fast-fail
        # gate, not a false dependency.
        r = analyse(wf({"quick": {"steps": []},
                        "exhaustive": {"needs": "quick", "steps": []}}))
        self.assertEqual(r["edges"][0]["verdict"], "LIKELY")
        self.assertEqual(r["saving"], 0)
