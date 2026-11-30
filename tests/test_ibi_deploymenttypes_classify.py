#!/usr/bin/env python3
"""Test Deployment Types classification through its command-line interface.

A completed test failure prints 1 but exits 0 so reporting can continue.
Invalid reports and suite/execution errors must exit nonzero instead.

Run from the repository root:
    python3 -m unittest discover -s tests -p 'test_ibi_deploymenttypes_classify.py' -v
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts/ran/ibi-deploymenttypes-classify.py"
PASSED_CASE = '<testcase name="[It] detects IBI deployment"/>'
FAILED_CASE = (
    '<testcase name="[It] detects IBI deployment">'
    '<failure type="failed">Expected IBI deployment</failure></testcase>'
)
SKIPPED_CASE = '<testcase name="[It] detects another deployment"><skipped/></testcase>'


class DeploymentTypesClassifyTest(unittest.TestCase):
    def run_classifier(self, xml, runner_rc=0):
        with tempfile.TemporaryDirectory(prefix="ibi-classify-test-") as tmp:
            report = Path(tmp) / "deployment_suite_test_junit.xml"
            if xml is not None:
                report.write_text(xml, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(SCRIPT_PATH), str(report), str(runner_rc)],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )

    def assert_rejected(self, result, message):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn(message, result.stderr)

    def test_passed_reports_with_skipped_tests(self):
        suite = (
            '<testsuite><properties><property name="SpecialSuiteFailureReason" value=""/>'
            '</properties><testcase name="[BeforeSuite] setup"/>'
            f'{PASSED_CASE}{SKIPPED_CASE}</testsuite>'
        )
        for root, xml in (
            ("testsuite", suite),
            ("testsuites", f"<testsuites>{suite}</testsuites>"),
        ):
            with self.subTest(root=root):
                result = self.run_classifier(xml)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "0\n")
                self.assertEqual(result.stderr, "")

    def test_completed_test_failure_is_returned_for_reporting(self):
        xml = f"<testsuite>{PASSED_CASE}{FAILED_CASE}{SKIPPED_CASE}</testsuite>"
        # A recorded assertion failure must never become a pass, even if the
        # runner returned zero. Classification itself still succeeds.
        for runner_rc in (0, 1):
            with self.subTest(runner_rc=runner_rc):
                result = self.run_classifier(xml, runner_rc)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "1\n")
                self.assertEqual(result.stderr, "")

    def test_no_executed_tests_is_rejected(self):
        for case, body in (
            ("empty", ""),
            ("hooks-only", '<testcase name="[BeforeSuite] setup"/>'),
            ("all-skipped", SKIPPED_CASE),
        ):
            with self.subTest(case=case):
                result = self.run_classifier(f"<testsuite>{body}</testsuite>")
                self.assert_rejected(result, "did not execute any test cases")

    def test_suite_and_execution_errors_override_test_failures(self):
        errors = {
            "setup": '<testcase name="[BeforeAll] setup"><failure/></testcase>',
            "teardown": '<testcase name="[AfterAll] teardown"><failure/></testcase>',
            "reporting": '<testcase name="[ReportAfterSuite] report"><failure/></testcase>',
            "execution": '<testcase name="[It] executes"><error/></testcase>',
            "aborted": '<testcase name="[It] executes"><failure type="aborted"/></testcase>',
            "suite": (
                '<properties><property name="SpecialSuiteFailureReason" '
                'value="Suite timed out"/></properties>'
            ),
        }
        for case, error in errors.items():
            with self.subTest(case=case):
                xml = f"<testsuite>{FAILED_CASE}{error}</testsuite>"
                result = self.run_classifier(xml, runner_rc=1)
                self.assert_rejected(result, "execution or suite setup/teardown error")

    def test_runner_failure_without_test_failure_is_rejected(self):
        result = self.run_classifier(f"<testsuite>{PASSED_CASE}</testsuite>", runner_rc=1)
        self.assert_rejected(result, "runner failed without a matching JUnit test failure")

    def test_invalid_reports_are_rejected(self):
        for case, xml, message in (
            ("malformed", "<testsuite>", "Cannot parse"),
            ("wrong-root", f"<report>{PASSED_CASE}</report>", "Unexpected JUnit root element"),
        ):
            with self.subTest(case=case):
                self.assert_rejected(self.run_classifier(xml), message)

    def test_missing_report_is_rejected(self):
        self.assert_rejected(self.run_classifier(None), "Cannot read")


if __name__ == "__main__":
    unittest.main()
