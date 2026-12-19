"""Tests for CompetitionOps Agent.

Run: python3 -m unittest competitionops.test_app
"""

import unittest

try:
    from competitionops.app import ATTEMPT_MULT, CompetitionOps
except ImportError:  # running inside the package directory
    from app import ATTEMPT_MULT, CompetitionOps


class CompetitionOpsTest(unittest.TestCase):
    def setUp(self):
        self.ops = CompetitionOps(":memory:")

    def tearDown(self):
        self.ops.ledger.close()

    def test_plan_quota_and_sealed(self):
        plan = self.ops.daily_plan()
        # Active quota is 14 of a gross 15; the sealed contest's
        # quota is never scheduled.
        self.assertEqual(plan["total_quota"], 14)
        self.assertEqual(plan["gross_quota"], 15)
        self.assertEqual(plan["total_remaining"], 14)
        self.assertEqual(ATTEMPT_MULT, 4)
        self.assertEqual(plan["attempt_mult"], 4)
        sealed = [i for i in plan["items"] if i["sealed"]]
        self.assertEqual(len(sealed), 1)
        self.assertEqual(sealed[0]["quota"], 0)
        self.assertEqual(sealed[0]["remaining"], 0)

    def test_probe_must_change_exactly_one_variable(self):
        with self.assertRaises(ValueError):
            self.ops.record_probe(
                "demo-hackathon", changes={"ALPHA": 1, "BETA": 2})
        with self.assertRaises(ValueError):
            self.ops.record_probe(
                "demo-hackathon", variable=["ALPHA", "BETA"], value=1)
        probe = self.ops.record_probe(
            "demo-hackathon", variable="ALPHA", value=1, outcome="keep")
        self.assertEqual(probe["variable"], "ALPHA")
        self.assertEqual(probe["outcome"], "keep")

    def test_preflight_clean_passes_and_dirty_fails(self):
        clean = self.ops.preflight([
            {"name": "README.md", "content": "# Demo\n\nAll good.\n"},
            {"name": "app.py", "content": "print('hello')\n"},
        ])
        self.assertTrue(clean["ok"])
        self.assertEqual(clean["issues"], [])

        fake_key = "sk-" + "x" * 24  # built at runtime, not a real key
        dirty = self.ops.preflight([
            {"name": "notes.txt",
             "content": "key = " + fake_key + "\n# TODO finish this\n"},
        ])
        self.assertFalse(dirty["ok"])
        self.assertGreaterEqual(len(dirty["issues"]), 2)
        rules = {issue["rule"] for issue in dirty["issues"]}
        self.assertIn("secret", rules)
        self.assertIn("placeholder", rules)

    def test_audit_records_all_three_agents(self):
        self.ops.daily_plan()
        self.ops.record_probe(
            "demo-hackathon", variable="ALPHA", value=1, outcome="keep")
        self.ops.preflight([
            {"name": "README.md", "content": "# Demo\n"}])
        actors = {entry["actor"] for entry in self.ops.audit()["entries"]}
        self.assertTrue({"planner", "executor", "auditor"} <= actors)


if __name__ == "__main__":
    unittest.main()
