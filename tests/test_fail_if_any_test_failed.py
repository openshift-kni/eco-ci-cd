#!/usr/bin/env python3
"""Tests for scripts/fail_if_any_test_failed.py.

Covers flat report discovery, the deliberately non-recursive lookup
(directories handed over between CI steps only carry flat regular
files), known-failure matching, malformed XML handling, and the
fail-safe behavior when no XML files are found.
"""

import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "fail_if_any_test_failed.py"

PASSING_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<testsuites name="suite" tests="1" failures="0">\n'
    '<testsuite name="cluster" tests="1" failures="0">\n'
    '<testcase name="it works" classname="a.b"/>\n'
    '</testsuite>\n'
    '</testsuites>\n'
)

FAILING_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<testsuites name="suite" tests="1" failures="1">\n'
    '<testsuite name="cluster" tests="1" failures="1">\n'
    '<testcase name="it fails" classname="a.b">\n'
    '<failure message="boom" type="Error">boom</failure>\n'
    '</testcase>\n'
    '</testsuite>\n'
    '</testsuites>\n'
)


def load_script():
    """Import the script as a module."""
    spec = importlib.util.spec_from_file_location(
        "fail_if_any_test_failed", SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VerifyJunitReportsTest(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        tmp = tempfile.TemporaryDirectory(prefix="fail-if-any-verify-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = {"KNOWN_FAILURES": "[]"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_xml(self, rel_path, content):
        path = self.base / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def verify(self, directory=None):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = self.script.verify_junit_reports(str(directory or self.base))
        return rc, output.getvalue()

    def test_flat_cluster_context_reports_are_found(self):
        # Layout written by the SLCM gather-report step after the
        # flatten fix in openshift/release: flat junit_*_cluster-context.xml.
        self.write_xml("junit_deployment-tests_cluster-context.xml", PASSING_XML)
        self.write_xml("junit_latency-tests_cluster-context.xml", PASSING_XML)
        # Handoff files created by the step must not count as reports.
        (self.base / "job_status.txt").write_text("Failed\n", encoding="utf-8")
        (self.base / "skip.txt").write_text("", encoding="utf-8")

        rc, output = self.verify()

        self.assertEqual(rc, 0)
        self.assertIn("Found 2 XML file(s) to verify", output)
        self.assertIn("  - junit_deployment-tests_cluster-context.xml", output)
        self.assertIn("All tests passed", output)

    def test_flat_cluster_context_failure_fails_the_run(self):
        self.write_xml("junit_deployment-tests_cluster-context.xml", PASSING_XML)
        self.write_xml("junit_dpdk-tests_cluster-context.xml", FAILING_XML)

        rc, output = self.verify()

        self.assertEqual(rc, 1)
        self.assertIn("FAILED: it fails", output)
        self.assertIn("1 test(s) failed", output)

    def test_nested_reports_are_not_scanned(self):
        # The lookup is deliberately non-recursive: directories handed over
        # between CI steps (e.g. the secret-backed SHARED_DIR) only carry
        # flat regular files, so nested reports must not pass the run
        # silently — they make it fail loudly instead.
        self.write_xml(Path("junit_x") / "cluster-context.xml", PASSING_XML)

        rc, output = self.verify()

        self.assertEqual(rc, 1)
        self.assertIn("No XML files found", output)

    def test_flat_reports_are_verified(self):
        self.write_xml("report.xml", PASSING_XML)

        rc, output = self.verify()

        self.assertEqual(rc, 0)
        self.assertIn("  - report.xml", output)

    def test_no_xml_files_fails(self):
        rc, output = self.verify()

        self.assertEqual(rc, 1)
        self.assertIn("No XML files found", output)

    def test_missing_directory_fails(self):
        rc, output = self.verify(directory=self.base / "does-not-exist")

        self.assertEqual(rc, 1)
        self.assertIn("does not exist", output)

    def test_malformed_xml_fails(self):
        self.write_xml("malformed.xml", "this is not xml")

        rc, output = self.verify()

        self.assertEqual(rc, 1)
        self.assertIn("Error parsing", output)

    def test_known_failure_plain_string_is_ignored(self):
        self.write_xml("report.xml", FAILING_XML)

        with mock.patch.dict(os.environ, {"KNOWN_FAILURES": '["it fails"]'}):
            rc, output = self.verify()

        self.assertEqual(rc, 0)
        self.assertIn("SKIPPED (known failure): it fails", output)

    def test_known_failure_object_is_ignored(self):
        self.write_xml("report.xml", FAILING_XML)
        known = '[{"test_id": "it fails", "url": "https://issues.example.com/123"}]'

        with mock.patch.dict(os.environ, {"KNOWN_FAILURES": known}):
            rc, _ = self.verify()

        self.assertEqual(rc, 0)

    def test_unknown_failure_still_fails_when_known_failures_set(self):
        self.write_xml("report.xml", FAILING_XML)

        with mock.patch.dict(os.environ, {"KNOWN_FAILURES": '["another test"]}'}):
            rc, _ = self.verify()

        self.assertEqual(rc, 1)

    def test_invalid_known_failures_json_is_tolerated(self):
        self.write_xml("report.xml", PASSING_XML)

        with mock.patch.dict(os.environ, {"KNOWN_FAILURES": "not json"}):
            rc, output = self.verify()

        self.assertEqual(rc, 0)
        self.assertIn("Warning: Failed to parse KNOWN_FAILURES", output)


class MainTest(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        tmp = tempfile.TemporaryDirectory(prefix="fail-if-any-main-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def run_main(self, env):
        output = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stdout(output):
                rc = self.script.main()
        return rc, output.getvalue()

    def test_main_prefers_tests_dir_over_shared_dir(self):
        tests_dir = self.base / "tests"
        tests_dir.mkdir()
        (tests_dir / "junit_a_cluster-context.xml").write_text(
            PASSING_XML, encoding="utf-8"
        )
        shared_dir = self.base / "shared"
        shared_dir.mkdir()

        rc, output = self.run_main({
            "TESTS_DIR": str(tests_dir),
            "SHARED_DIR": str(shared_dir),
            "KNOWN_FAILURES": "[]",
        })

        self.assertEqual(rc, 0)
        self.assertIn(f"Using Directory {tests_dir}", output)

    def test_main_falls_back_to_shared_dir(self):
        shared_dir = self.base / "shared"
        shared_dir.mkdir()
        (shared_dir / "report.xml").write_text(FAILING_XML, encoding="utf-8")

        rc, output = self.run_main({
            "SHARED_DIR": str(shared_dir),
            "KNOWN_FAILURES": "[]",
        })

        self.assertEqual(rc, 1)
        self.assertIn(f"Using Directory {shared_dir}", output)

    def test_main_defaults_to_current_directory(self):
        workdir = self.base / "cwd"
        workdir.mkdir()
        (workdir / "report.xml").write_text(PASSING_XML, encoding="utf-8")

        original_cwd = os.getcwd()
        os.chdir(workdir)
        self.addCleanup(os.chdir, original_cwd)

        rc, output = self.run_main({"KNOWN_FAILURES": "[]"})

        self.assertEqual(rc, 0)
        self.assertIn("Using Directory .", output)


if __name__ == "__main__":
    unittest.main()
