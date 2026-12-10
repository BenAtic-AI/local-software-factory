from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

from local_factory.evaluator import _executed_test_count, run_checks


class EvaluationEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        (self.work / "tests").mkdir()
        self.logs = self.root / "logs"

    def unittest_command(self):
        return {"name": "tests", "argv": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
                "timeout_seconds": 10, "require_tests": True}

    def test_real_passing_tests_produce_persistent_evidence(self):
        (self.work / "tests" / "test_behavior.py").write_text(
            "import unittest\nclass Behavior(unittest.TestCase):\n"
            "    def test_contract(self):\n        self.assertEqual(2 + 2, 4)\n"
        )
        result = run_checks(self.work, {"commands": [self.unittest_command()]}, self.logs)
        self.assertTrue(result["passed"])
        check = result["checks"][0]
        self.assertEqual(check["tests_executed"], 1)
        self.assertEqual(check["exit_code"], 0)
        self.assertIn("Ran 1 test", Path(check["log_path"]).read_text())

    def test_test_failure_is_not_changed_by_a_successful_build(self):
        (self.work / "tests" / "test_behavior.py").write_text(
            "import unittest\nclass Behavior(unittest.TestCase):\n"
            "    def test_contract(self):\n        self.assertEqual(2 + 2, 5)\n"
        )
        command = {"name": "build", "argv": [sys.executable, "-c", "print('build complete')"],
                   "timeout_seconds": 10, "require_tests": False}
        result = run_checks(self.work, {"commands": [command, self.unittest_command()]}, self.logs)
        self.assertFalse(result["passed"])
        self.assertTrue(result["checks"][0]["passed"])
        self.assertNotEqual(result["checks"][1]["exit_code"], 0)

    def test_zero_tests_cannot_report_success(self):
        result = run_checks(self.work, {"commands": [self.unittest_command()]}, self.logs)
        self.assertFalse(result["passed"])
        self.assertEqual(result["checks"][0]["tests_executed"], 0)

    def test_all_skipped_tests_cannot_report_success(self):
        (self.work / "tests" / "test_behavior.py").write_text(
            "import unittest\nclass Behavior(unittest.TestCase):\n"
            "    @unittest.skip('not implemented')\n"
            "    def test_contract(self):\n        self.fail()\n"
        )
        result = run_checks(self.work, {"commands": [self.unittest_command()]}, self.logs)
        self.assertFalse(result["passed"])
        self.assertEqual(result["checks"][0]["tests_executed"], 0)

    def test_timeout_is_a_failed_check_and_is_logged(self):
        command = {"name": "hang", "argv": [sys.executable, "-c", "import time; time.sleep(5)"],
                   "timeout_seconds": 0.1, "require_tests": False}
        result = run_checks(self.work, {"commands": [command]}, self.logs)
        self.assertFalse(result["passed"])
        self.assertTrue(result["checks"][0]["timed_out"])
        self.assertEqual(result["checks"][0]["exit_code"], 124)
        self.assertIn("Timed out", (self.logs / "hang.log").read_text())

    def test_missing_executable_is_a_failed_check_with_a_useful_error(self):
        command = {"name": "missing", "argv": ["factory-command-that-does-not-exist"],
                   "timeout_seconds": 1, "require_tests": False}
        result = run_checks(self.work, {"commands": [command]}, self.logs)
        self.assertFalse(result["passed"])
        self.assertEqual(result["checks"][0]["exit_code"], 127)
        self.assertIn("Executable not found", result["checks"][0]["summary"])

    def test_empty_gate_and_unsafe_log_names_are_rejected(self):
        with self.assertRaises(ValueError):
            run_checks(self.work, {"commands": []}, self.logs)
        command = self.unittest_command()
        command["name"] = "../escape"
        with self.assertRaises(ValueError):
            run_checks(self.work, {"commands": [command]}, self.logs)

    def test_positive_test_evidence_for_supported_other_runners(self):
        self.assertEqual(_executed_test_count(["pytest", "tests"], "2 passed, 1 skipped in 0.2s"), 2)
        self.assertEqual(_executed_test_count(["pytest"], "3 skipped in 0.2s"), 0)
        self.assertEqual(_executed_test_count(["dotnet", "test"],
                         "Passed! - Failed: 0, Passed: 7, Skipped: 2, Total: 9"), 7)
        self.assertEqual(_executed_test_count(["dotnet", "test"],
                         "Passed! - Failed: 0, Passed: 0, Skipped: 4, Total: 4"), 0)
        self.assertIsNone(_executed_test_count(["python", "-c", "print('Ran 1 test in 1s')"],
                          "Ran 1 test in 1s"))


if __name__ == "__main__":
    unittest.main()
