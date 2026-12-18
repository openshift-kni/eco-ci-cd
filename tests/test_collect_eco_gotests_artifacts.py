#!/usr/bin/env python3
"""Tests for scripts/collect-eco-gotests-artifacts.py.

Covers testsuite renaming, the single shared report directory, k8sreporter
zip exclusions, must-gather tar sanitation at the zip boundary, and the
per-suite error isolation in main().
"""

import importlib.util
import io
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Optional, Union
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "collect-eco-gotests-artifacts.py"

JUNIT_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<testsuites name="old-top" tests="1" failures="0">\n'
    '<testsuite name="old-inner" tests="1">\n'
    '<testcase name="it works" classname="a.b"/>\n'
    '</testsuite>\n'
    '</testsuites>\n'
)

MGC_LOG_CONTENT = (
    "hub auth token byapikey/abc123.DEF-ghi~ used from 192.168.2.1\n"
)

# Mimics the must-gather-clean boundary: requires -c/-i/-o/-r, validates
# the obfuscation policy, copies the input tree to -o with secrets
# replaced and writes a confidential report.yaml into -r.
FAKE_CLEANER = """\
import os
import sys

opts = {}
args = sys.argv[1:]
for flag in ("-c", "-i", "-o", "-r"):
    if flag not in args:
        sys.exit(3)
    opts[flag] = args[args.index(flag) + 1]

sys.stdout.write("PRIVATE cleaner stdout\\n")
sys.stderr.write("PRIVATE cleaner stderr\\n")

with open(opts["-c"], encoding="utf-8") as f:
    policy = f.read()
for expected in ("byapikey/[A-Za-z0-9._~-]+", 'kind: "Secret"',
                 "type: IP", "type: MAC"):
    if expected not in policy:
        sys.exit(3)

for root, _, filenames in os.walk(opts["-i"]):
    rel = os.path.relpath(root, opts["-i"])
    out_root = opts["-o"] if rel == "." else os.path.join(opts["-o"], rel)
    os.makedirs(out_root, exist_ok=True)
    for filename in filenames:
        with open(os.path.join(root, filename), "rb") as f:
            data = f.read()
        data = data.replace(b"192.168.2.1", b"x-ipv4-0000000001-x")
        data = data.replace(b"byapikey/abc123.DEF-ghi~", b"x-byapikey-x")
        with open(os.path.join(out_root, filename), "wb") as f:
            f.write(data)

os.makedirs(opts["-r"], exist_ok=True)
with open(os.path.join(opts["-r"], "report.yaml"), "w", encoding="utf-8") as f:
    f.write("replacements: 192.168.2.1 -> x-ipv4-0000000001-x\\n")
"""


def make_tar(
    path: Path,
    files: Optional[dict[str, Union[str, bytes]]] = None,
    symlinks: Optional[dict[str, str]] = None,
    fifos: Optional[list[str]] = None,
) -> None:
    """Build a tar archive with regular files, symlinks and fifo entries."""
    files = files or {}
    symlinks = symlinks or {}
    fifos = fifos or []
    with tarfile.open(path, "w") as tf:
        for name, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        for name, target in symlinks.items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
        for name in fifos:
            info = tarfile.TarInfo(name)
            info.type = tarfile.FIFOTYPE
            tf.addfile(info)


def read_tar_members(data: bytes) -> dict[str, bytes]:
    """Return {member name: content} for the regular members of a tar."""
    with io.BytesIO(data) as buf, tarfile.open(fileobj=buf) as tf:
        return {
            member.name: tf.extractfile(member).read()
            for member in tf.getmembers()
            if member.isreg()
        }


def load_script() -> ModuleType:
    """Import the dash-named script as a module."""
    spec = importlib.util.spec_from_file_location(
        "collect_eco_gotests_artifacts", SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WriteXmlWithRenamedTestsuitesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.script = load_script()
        tmp = tempfile.TemporaryDirectory(prefix="eco-gotests-rename-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_renames_testsuite_names_and_leaves_source_untouched(self) -> None:
        src = self.base / "report_testrun.xml"
        src.write_text(JUNIT_XML, encoding="utf-8")
        dst = self.base / "out.xml"

        self.script.write_xml_with_renamed_testsuites(str(src), str(dst), "oran-provision")

        result = dst.read_text(encoding="utf-8")
        self.assertIn('testsuites name="oran-provision"', result)
        self.assertIn('testsuite name="oran-provision"', result)
        self.assertNotIn("old-top", result)
        self.assertNotIn("old-inner", result)
        self.assertIn('<testcase name="it works"', result)
        self.assertEqual(src.read_text(encoding="utf-8"), JUNIT_XML)


class CollectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.script = load_script()
        tmp = tempfile.TemporaryDirectory(prefix="eco-gotests-collect-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def suite_report_dir(self, suite: str = "oran-provision") -> Path:
        report_dir = self.base / f"eco_gotests_{suite}" / "report"
        report_dir.mkdir(parents=True, exist_ok=True)
        return report_dir

    def make_out_dirs(self) -> dict[str, Path]:
        out = {
            "report": self.base / "out" / "junit",
            "k8s_reporter": self.base / "out" / "k8s",
            "artifacts": self.base / "out" / "artifacts",
        }
        for path in out.values():
            path.mkdir(parents=True, exist_ok=True)
        return out

    def test_prepare_report_files_writes_one_renamed_copy(self) -> None:
        report_dir = self.suite_report_dir()
        junit = report_dir / "oran_suite_test_junit.xml"
        junit.write_text(JUNIT_XML, encoding="utf-8")
        (report_dir / "report_testrun.xml").write_text(
            '<testsuites name="polarion-old"/>\n', encoding="utf-8"
        )
        report_out = self.make_out_dirs()["report"]

        self.script.prepare_report_files(
            "oran-provision", str(report_dir), str(report_out)
        )

        # Originals are left untouched; the one published copy carries the
        # suite name and the lossy report_testrun aggregate is not copied.
        self.assertEqual(junit.read_text(encoding="utf-8"), JUNIT_XML)
        self.assertEqual(
            [path.name for path in report_out.iterdir()],
            ["oran-provision_suite_test.xml"],
        )
        published = (report_out / "oran-provision_suite_test.xml").read_text(
            encoding="utf-8"
        )
        self.assertIn('testsuites name="oran-provision"', published)
        self.assertIn('testsuite name="oran-provision"', published)

    def test_prepare_report_files_preserves_crlf_line_endings(self) -> None:
        report_dir = self.suite_report_dir()
        junit = report_dir / "oran_suite_test_junit.xml"
        original = JUNIT_XML.replace("\n", "\r\n").encode("utf-8")
        junit.write_bytes(original)
        report_out = self.make_out_dirs()["report"]

        self.script.prepare_report_files(
            "oran-provision", str(report_dir), str(report_out)
        )

        self.assertEqual(junit.read_bytes(), original)
        copy = report_out / "oran-provision_suite_test.xml"
        self.assertIn(b"\r\n", copy.read_bytes())

    def test_create_k8sreporter_zip_excludes_xml_only(self) -> None:
        report_dir = self.suite_report_dir()
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        (report_dir / "sub").mkdir()
        (report_dir / "sub" / "extra.log").write_text("extra\n", encoding="utf-8")
        (report_dir / "oran_suite_test_junit.xml").write_text(JUNIT_XML, encoding="utf-8")
        (report_dir / "oran_pods_specs.log").write_text("pod spec\n", encoding="utf-8")
        k8s_dir = self.make_out_dirs()["k8s_reporter"]

        self.script.create_k8sreporter_zip("oran-provision", str(report_dir), str(k8s_dir))

        names = zipfile.ZipFile(k8s_dir / "oran-provision_k8sreporter.zip").namelist()
        self.assertEqual(
            sorted(names), ["events.log", "oran_pods_specs.log", "sub/extra.log"]
        )

    def test_create_k8sreporter_zip_skipped_without_files(self) -> None:
        report_dir = self.suite_report_dir()
        (report_dir / "only.xml").write_text("<a/>\n", encoding="utf-8")
        k8s_dir = self.make_out_dirs()["k8s_reporter"]

        self.script.create_k8sreporter_zip("oran-provision", str(report_dir), str(k8s_dir))

        self.assertEqual(list(k8s_dir.iterdir()), [])

    def test_stage_suite_artifacts(self) -> None:
        report_dir = self.suite_report_dir()
        (report_dir / "oran_suite_test_junit.xml").write_text(JUNIT_XML, encoding="utf-8")
        (report_dir / "report_testrun.xml").write_text(
            '<testsuites name="pol-original"/>\n', encoding="utf-8"
        )
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        out = self.make_out_dirs()

        self.script.prepare_report_files(
            "oran-provision", str(report_dir), str(out["report"])
        )
        self.script.create_k8sreporter_zip(
            "oran-provision", str(report_dir), str(out["k8s_reporter"])
        )
        self.script.stage_suite_artifacts(
            "oran-provision", str(report_dir), str(out["report"]),
            str(out["k8s_reporter"]), str(out["artifacts"]),
        )

        suite_dir = out["artifacts"] / "junit_eco_gotests_oran-provision"
        # The published copy is renamed, the raw report is kept, report_testrun
        # is untouched, the zip is included and logs are not.
        published = (suite_dir / "oran-provision_suite_test.xml").read_text(
            encoding="utf-8"
        )
        self.assertIn('testsuites name="oran-provision"', published)
        self.assertNotIn("old-top", published)
        self.assertTrue((suite_dir / "oran_suite_test_junit.xml").exists())
        self.assertIn(
            'name="pol-original"',
            (suite_dir / "report_testrun.xml").read_text(encoding="utf-8"),
        )
        self.assertTrue((suite_dir / "oran-provision_k8sreporter.zip").exists())
        self.assertFalse(list(suite_dir.glob("*.log")))

    def test_prepare_report_files_skips_missing_ginkgo_report(self) -> None:
        report_dir = self.suite_report_dir()
        (report_dir / "report_testrun.xml").write_text(
            '<testsuites name="polarion-old"/>\n', encoding="utf-8"
        )
        out = self.make_out_dirs()

        self.script.prepare_report_files(
            "oran-provision", str(report_dir), str(out["report"])
        )

        self.assertEqual(list(out["report"].iterdir()), [])

    def test_prepare_report_files_uses_single_ginkgo_destination(self) -> None:
        # With several *suite_test_junit.xml matches, only the first is used
        # and a single destination file is produced.
        report_dir = self.suite_report_dir()
        for name in ("a_suite_test_junit.xml", "b_suite_test_junit.xml"):
            (report_dir / name).write_text(JUNIT_XML, encoding="utf-8")
        out = self.make_out_dirs()

        self.script.prepare_report_files(
            "oran-provision", str(report_dir), str(out["report"])
        )

        produced = list(out["report"].glob("*.xml"))
        self.assertEqual(
            produced, [out["report"] / "oran-provision_suite_test.xml"]
        )


class MustGatherSanitationTest(unittest.TestCase):
    """Sanitation of oran-must-gather.tar at the k8sreporter zip boundary."""

    def setUp(self) -> None:
        self.script = load_script()
        tmp = tempfile.TemporaryDirectory(prefix="eco-gotests-mgc-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def suite_report_dir(self, suite: str = "oran-provision") -> Path:
        report_dir = self.base / f"eco_gotests_{suite}" / "report"
        report_dir.mkdir(parents=True, exist_ok=True)
        return report_dir

    def provision_cleaner(
        self, suite: str = "oran-provision", body: str = FAKE_CLEANER
    ) -> Path:
        suite_dir = self.base / f"eco_gotests_{suite}"
        suite_dir.mkdir(parents=True, exist_ok=True)
        cleaner = suite_dir / "must-gather-clean"
        cleaner.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        cleaner.chmod(0o755)
        return cleaner

    def make_k8s_dir(self) -> Path:
        k8s_dir = self.base / "out" / "k8s"
        k8s_dir.mkdir(parents=True, exist_ok=True)
        return k8s_dir

    @staticmethod
    def zip_members(zip_path: Path) -> list[str]:
        with zipfile.ZipFile(zip_path) as zf:
            return sorted(zf.namelist())

    @staticmethod
    def zip_member(zip_path: Path, name: str) -> bytes:
        with zipfile.ZipFile(zip_path) as zf:
            return zf.read(name)

    def test_tar_sanitized_before_entering_zip(self) -> None:
        report_dir = self.suite_report_dir()
        tar_path = report_dir / "oran-must-gather.tar"
        make_tar(tar_path, files={"logs/app.log": MGC_LOG_CONTENT,
                                  "nested/deep.txt": "nested\n"})
        original = tar_path.read_bytes()
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        (report_dir / "oran_suite_test_junit.xml").write_text(
            JUNIT_XML, encoding="utf-8"
        )
        self.provision_cleaner()

        self.script.create_k8sreporter_zip(
            "oran-provision", str(report_dir), str(self.make_k8s_dir())
        )

        zip_path = self.base / "out" / "k8s" / "oran-provision_k8sreporter.zip"
        self.assertEqual(
            self.zip_members(zip_path), ["events.log", "oran-must-gather.tar"]
        )
        # The source tar and the report directory are left untouched.
        self.assertEqual(tar_path.read_bytes(), original)

        cleaned = self.zip_member(zip_path, "oran-must-gather.tar")
        self.assertNotEqual(cleaned, original)
        members = read_tar_members(cleaned)
        self.assertEqual(sorted(members), ["logs/app.log", "nested/deep.txt"])
        self.assertNotIn(b"192.168.2.1", members["logs/app.log"])
        self.assertNotIn(b"byapikey/abc123.DEF-ghi~", members["logs/app.log"])
        self.assertIn(b"x-ipv4-0000000001-x", members["logs/app.log"])
        self.assertEqual(members["nested/deep.txt"], b"nested\n")
        self.assertEqual(
            sorted(path.name for path in report_dir.iterdir()),
            ["events.log", "oran-must-gather.tar", "oran_suite_test_junit.xml"],
        )

    def test_failed_cleaner_omits_tar_keeps_diagnostics(self) -> None:
        report_dir = self.suite_report_dir()
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        self.provision_cleaner(
            body="import sys\n"
                 "sys.stderr.write('PRIVATE cleaner stderr')\n"
                 "sys.exit(1)\n"
        )

        with self.assertLogs(level="WARNING") as logs:
            self.script.create_k8sreporter_zip(
                "oran-provision", str(report_dir), str(self.make_k8s_dir())
            )

        zip_path = self.base / "out" / "k8s" / "oran-provision_k8sreporter.zip"
        self.assertEqual(self.zip_members(zip_path), ["events.log"])
        self.assertTrue(
            any("must-gather cleaning failed" in message for message in logs.output)
        )
        self.assertFalse(any("PRIVATE" in message for message in logs.output))

    def test_uncleanable_only_tar_publishes_no_zip(self) -> None:
        report_dir = self.suite_report_dir()
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        (report_dir / "oran_suite_test_junit.xml").write_text(
            JUNIT_XML, encoding="utf-8"
        )
        self.provision_cleaner(body="import sys\nsys.exit(1)\n")

        with self.assertLogs(level="WARNING"):
            self.script.create_k8sreporter_zip(
                "oran-provision", str(report_dir), str(self.make_k8s_dir())
            )

        self.assertEqual(list((self.base / "out" / "k8s").iterdir()), [])

    def test_missing_cleaner_omits_tar(self) -> None:
        report_dir = self.suite_report_dir()
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")

        with self.assertLogs(level="WARNING") as logs:
            self.script.create_k8sreporter_zip(
                "oran-provision", str(report_dir), str(self.make_k8s_dir())
            )

        zip_path = self.base / "out" / "k8s" / "oran-provision_k8sreporter.zip"
        self.assertEqual(self.zip_members(zip_path), ["events.log"])
        self.assertTrue(
            any("binary not found" in message for message in logs.output)
        )

    def test_timed_out_cleaner_omits_tar(self) -> None:
        report_dir = self.suite_report_dir()
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        self.provision_cleaner(body="import time\ntime.sleep(60)\n")

        with mock.patch.object(self.script, "MUST_GATHER_CLEAN_TIMEOUT", 1):
            with self.assertLogs(level="WARNING") as logs:
                self.script.create_k8sreporter_zip(
                    "oran-provision", str(report_dir), str(self.make_k8s_dir())
                )

        self.assertEqual(list((self.base / "out" / "k8s").iterdir()), [])
        self.assertTrue(
            any("must-gather cleaning failed" in message for message in logs.output)
        )

    def test_unsafe_tar_entries_not_extracted(self) -> None:
        report_dir = self.suite_report_dir()
        tar_path = report_dir / "oran-must-gather.tar"
        make_tar(
            tar_path,
            files={"../escape.txt": "escaped\n", "logs/ok.log": MGC_LOG_CONTENT},
            symlinks={"secret-link": "/etc/passwd"},
            fifos=["service-pipe"],
        )
        original = tar_path.read_bytes()
        self.provision_cleaner()

        with self.assertLogs(level="WARNING") as logs:
            self.script.create_k8sreporter_zip(
                "oran-provision", str(report_dir), str(self.make_k8s_dir())
            )

        zip_path = self.base / "out" / "k8s" / "oran-provision_k8sreporter.zip"
        cleaned = self.zip_member(zip_path, "oran-must-gather.tar")
        members = read_tar_members(cleaned)
        # Only the safe regular file reached the cleaner and the zip.
        self.assertEqual(sorted(members), ["logs/ok.log"])
        self.assertNotIn(b"192.168.2.1", members["logs/ok.log"])
        self.assertEqual(tar_path.read_bytes(), original)
        self.assertTrue(any("3 unsafe" in message for message in logs.output))

    def test_safe_member_name_validation(self) -> None:
        safe = self.script._safe_member_name
        self.assertEqual(safe("logs/app.log"), "logs/app.log")
        self.assertEqual(safe("./logs/app.log"), "logs/app.log")
        self.assertEqual(safe("dir/"), "dir")
        self.assertEqual(safe("."), ".")
        self.assertIsNone(safe("../escape.txt"))
        self.assertIsNone(safe("/etc/passwd"))
        self.assertIsNone(safe("a/../../b"))
        self.assertIsNone(safe("a\\b"))
        self.assertIsNone(safe(""))

    def test_zip_write_failure_propagates(self) -> None:
        # Zip I/O errors must reach the existing per-suite failure path in
        # main(); only failures while building the cleaned tar are contained.
        report_dir = self.suite_report_dir()
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        self.provision_cleaner()

        with mock.patch.object(zipfile.ZipFile, "write",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.script.create_k8sreporter_zip(
                    "oran-provision", str(report_dir), str(self.make_k8s_dir())
                )

    def test_scratch_cleanup_failure_does_not_fail_run(self) -> None:
        # A cleanup failure after a successful clean must stay contained:
        # the cleaned tar is published, the warning carries no path or
        # error text, and the real scratch dir is still removed.
        report_dir = self.suite_report_dir()
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        self.provision_cleaner()

        class loud_stack(self.script.ExitStack):
            def close(self) -> None:
                super().close()
                raise OSError("cleanup boom")

        with mock.patch.object(self.script, "ExitStack", loud_stack):
            with self.assertLogs(level="WARNING") as logs:
                self.script.create_k8sreporter_zip(
                    "oran-provision", str(report_dir), str(self.make_k8s_dir())
                )

        zip_path = self.base / "out" / "k8s" / "oran-provision_k8sreporter.zip"
        self.assertEqual(
            self.zip_members(zip_path), ["events.log", "oran-must-gather.tar"]
        )
        self.assertTrue(
            any("Scratch cleanup" in message for message in logs.output)
        )
        self.assertFalse(any("cleanup boom" in message for message in logs.output))


class MainTest(unittest.TestCase):
    def setUp(self) -> None:
        self.script = load_script()
        tmp = tempfile.TemporaryDirectory(prefix="eco-gotests-main-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def run_main(self, suites: str) -> None:
        out = self.base / "out"
        argv = [
            "collect-eco-gotests-artifacts.py",
            "--suites", suites,
            "--eco-gotest-dir-prefix", str(self.base / "eco_gotests_"),
            "--junit-dir", str(out / "junit"),
            "--k8s-reporter-dir", str(out / "k8s"),
            "--artifacts-dir", str(out / "artifacts"),
        ]
        with mock.patch.object(sys, "argv", argv):
            return self.script.main()

    def test_failure_in_one_suite_does_not_block_others(self) -> None:
        good = self.base / "eco_gotests_good" / "report"
        good.mkdir(parents=True)
        (good / "good_suite_test_junit.xml").write_text(JUNIT_XML, encoding="utf-8")
        (good / "report_testrun.xml").write_text(
            '<testsuites name="x"/>\n', encoding="utf-8"
        )
        (good / "events.log").write_text("log\n", encoding="utf-8")

        bad = self.base / "eco_gotests_bad" / "report"
        bad.mkdir(parents=True)
        # Invalid UTF-8 makes the in-place rename fail for this suite only.
        (bad / "bad_suite_test_junit.xml").write_bytes(b'<testsuite name="\xff\xfe"/>')

        # Stale file from a previous run must be removed by the reset.
        stale = self.base / "out" / "junit"
        stale.mkdir(parents=True)
        (stale / "stale.xml").write_text("stale\n", encoding="utf-8")

        with self.assertRaises(SystemExit) as ctx:
            self.run_main("bad good")
        self.assertEqual(ctx.exception.code, 1)

        out = self.base / "out"
        self.assertTrue((out / "junit" / "good_suite_test.xml").exists())
        self.assertFalse((out / "junit" / "stale.xml").exists())
        self.assertTrue((out / "k8s" / "good_k8sreporter.zip").exists())
        self.assertFalse((out / "reports").exists())
        staged = out / "artifacts" / "junit_eco_gotests_good"
        self.assertTrue((staged / "good_suite_test.xml").exists())
        self.assertTrue((staged / "good_suite_test_junit.xml").exists())
        self.assertTrue((staged / "report_testrun.xml").exists())
        self.assertTrue((staged / "good_k8sreporter.zip").exists())

    def test_deprecated_report_junit_dir_warns(self) -> None:
        out = self.base / "out"

        with self.assertLogs(level="WARNING") as logs:
            with mock.patch.object(
                sys,
                "argv",
                [
                    "collect-eco-gotests-artifacts.py",
                    "--suites", "no-such-suite",
                    "--eco-gotest-dir-prefix", str(self.base / "eco_gotests_"),
                    "--junit-dir", str(out / "junit"),
                    "--k8s-reporter-dir", str(out / "k8s"),
                    "--artifacts-dir", str(out / "artifacts"),
                    "--report-junit-dir", str(out / "old-junit"),
                ],
            ):
                self.script.main()

        self.assertTrue(any("ignored" in message for message in logs.output))

    def test_deprecated_report_portal_dir_warns(self) -> None:
        out = self.base / "out"

        with self.assertLogs(level="WARNING") as logs:
            with mock.patch.object(
                sys,
                "argv",
                [
                    "collect-eco-gotests-artifacts.py",
                    "--suites", "no-such-suite",
                    "--eco-gotest-dir-prefix", str(self.base / "eco_gotests_"),
                    "--junit-dir", str(out / "junit"),
                    "--k8s-reporter-dir", str(out / "k8s"),
                    "--artifacts-dir", str(out / "artifacts"),
                    "--report-portal-dir", str(out / "reports" / "polarion"),
                ],
            ):
                self.script.main()

        self.assertTrue(any("ignored" in message for message in logs.output))

    def test_oran_label_runs_publish_distinct_reports(self) -> None:
        # O-RAN runs the same eco-gotests feature several times with different
        # label filters, so every run writes an identically named
        # oran_suite_test_junit.xml into its own report dir.
        features = (
            "oran-pre-provision",
            "oran-provision",
            "oran-post-provision",
            "oran-metal3-day2",
        )
        for feature in features:
            report_dir = self.base / f"eco_gotests_{feature}" / "report"
            report_dir.mkdir(parents=True)
            (report_dir / "oran_suite_test_junit.xml").write_text(
                JUNIT_XML, encoding="utf-8"
            )

        self.run_main(" ".join(features))

        out = self.base / "out" / "junit"
        self.assertEqual(
            sorted(path.name for path in out.iterdir()),
            sorted(f"{feature}_suite_test.xml" for feature in features),
        )
        for feature in features:
            content = (out / f"{feature}_suite_test.xml").read_text(encoding="utf-8")
            self.assertIn(f'testsuites name="{feature}"', content)
            self.assertIn(f'testsuite name="{feature}"', content)

    def test_duplicate_suite_names_are_rejected(self) -> None:
        with self.assertLogs(level="ERROR") as logs:
            with self.assertRaises(SystemExit) as ctx:
                self.run_main("oran-provision oran-provision")
        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(any("Duplicate suite names" in m for m in logs.output))

    def test_missing_report_dir_is_skipped(self) -> None:
        self.run_main("no-such-suite")  # must not raise
        self.assertEqual(list((self.base / "out" / "junit").iterdir()), [])

    def provision_cleaner(self, suite: str, body: str = FAKE_CLEANER) -> Path:
        suite_dir = self.base / f"eco_gotests_{suite}"
        suite_dir.mkdir(parents=True, exist_ok=True)
        cleaner = suite_dir / "must-gather-clean"
        cleaner.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        cleaner.chmod(0o755)
        return cleaner

    def test_main_sanitizes_must_gather_tar(self) -> None:
        report_dir = self.base / "eco_gotests_oran-provision" / "report"
        report_dir.mkdir(parents=True)
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        (report_dir / "oran_suite_test_junit.xml").write_text(
            JUNIT_XML, encoding="utf-8"
        )
        self.provision_cleaner("oran-provision")

        self.assertIsNone(self.run_main("oran-provision"))

        staged = self.base / "out" / "artifacts" / "junit_eco_gotests_oran-provision"
        zip_path = staged / "oran-provision_k8sreporter.zip"
        self.assertTrue(zip_path.exists())
        with zipfile.ZipFile(zip_path) as zf:
            names = sorted(zf.namelist())
            cleaned = zf.read("oran-must-gather.tar")
        self.assertEqual(names, ["events.log", "oran-must-gather.tar"])
        self.assertNotIn(b"192.168.2.1", cleaned)
        self.assertNotIn(b"byapikey/abc123.DEF-ghi~", cleaned)
        # No confidential cleaner report is staged anywhere.
        self.assertEqual(list(staged.glob("report.yaml")), [])
        self.assertTrue((staged / "oran-provision_suite_test.xml").exists())
        self.assertTrue(
            (self.base / "out" / "junit" / "oran-provision_suite_test.xml").exists()
        )

    def test_main_cleaning_failure_does_not_fail_run(self) -> None:
        report_dir = self.base / "eco_gotests_oran-provision" / "report"
        report_dir.mkdir(parents=True)
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        (report_dir / "oran_suite_test_junit.xml").write_text(
            JUNIT_XML, encoding="utf-8"
        )
        self.provision_cleaner("oran-provision", body="import sys\nsys.exit(1)\n")

        # A sanitation failure omits the tar but must not fail the run.
        self.assertIsNone(self.run_main("oran-provision"))

        staged = self.base / "out" / "artifacts" / "junit_eco_gotests_oran-provision"
        with zipfile.ZipFile(staged / "oran-provision_k8sreporter.zip") as zf:
            self.assertEqual(sorted(zf.namelist()), ["events.log"])
        self.assertTrue(
            (self.base / "out" / "junit" / "oran-provision_suite_test.xml").exists()
        )

    def test_main_scratch_allocation_failure_does_not_fail_run(self) -> None:
        # Scratch allocation is part of protected sanitation preparation:
        # a full or unwritable temp filesystem must omit the tar without
        # failing the suite or leaking the OS error text.
        report_dir = self.base / "eco_gotests_oran-provision" / "report"
        report_dir.mkdir(parents=True)
        make_tar(report_dir / "oran-must-gather.tar",
                 files={"logs/app.log": MGC_LOG_CONTENT})
        (report_dir / "events.log").write_text("events\n", encoding="utf-8")
        (report_dir / "oran_suite_test_junit.xml").write_text(
            JUNIT_XML, encoding="utf-8"
        )
        self.provision_cleaner("oran-provision")

        with mock.patch.object(
            self.script, "TemporaryDirectory",
            side_effect=OSError(28, "No space left on device"),
        ):
            with self.assertLogs(level="WARNING") as logs:
                self.assertIsNone(self.run_main("oran-provision"))

        staged = self.base / "out" / "artifacts" / "junit_eco_gotests_oran-provision"
        with zipfile.ZipFile(staged / "oran-provision_k8sreporter.zip") as zf:
            self.assertEqual(sorted(zf.namelist()), ["events.log"])
        self.assertTrue(
            (self.base / "out" / "junit" / "oran-provision_suite_test.xml").exists()
        )
        self.assertTrue(
            any("must-gather cleaning failed" in message for message in logs.output)
        )
        self.assertFalse(
            any("No space left" in message for message in logs.output)
        )


if __name__ == "__main__":
    unittest.main()
