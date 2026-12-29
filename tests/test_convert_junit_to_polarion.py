#!/usr/bin/env python3
"""Offline JUnit conversion tests using the real Polarion input reader."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

import yaml


def load_script(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


converter = load_script("convert-junit-to-polarion")
uploader = load_script("upload-polarion-report")
NMD = "NetworkMetricsDaemon Network interface metrics should be produced for the Pod's default interface"
SRIOV = ("[sriov] NUMA node alignment Validate the creation of a pod with excludeTopology set to False "
         "and an SRIOV interface in a different NUMA node than the pod")
DPDK = "dpdk VFS allocated for dpdk Validate a DPDK workload running inside a pod Should forward and receive packets"
QOS = "[ovs_qos] ovs_qos_egress validate egress QoS limitation Test limitations are correctly applied"
AMBIGUOUS = "[sriov] operator Configuration Resource Injector Should inject downward api volume"


def testcase(name, result=None, properties=()):
    case = ET.Element("testcase", name=name, time="1.25", classname="network")
    if properties:
        group = ET.SubElement(case, "properties")
        for key, value in properties:
            ET.SubElement(group, "property", name=key, value=value)
    if result:
        ET.SubElement(case, result, message="PRIVATE-DIAGNOSTIC").text = "original details"
    return case


class ConversionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="polarion-conversion-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "prepared"
        self.mapping = self.root / "mapping.yaml"
        rows = [("OCP-30033", NMD), ("OCP-63492", SRIOV), ("OCP-28079", DPDK),
                ("OCP-41036", QOS), ("OCP-41036", QOS),
                ("OCP-29398", AMBIGUOUS), ("OCP-47542", AMBIGUOUS)]
        self.mapping.write_text(yaml.safe_dump([{"Test_id": key, "Test_name": [name]}
                                                for key, name in rows]), encoding="utf-8")

    def report(self, filename, *cases):
        suite = ET.Element("testsuite", name="network")
        suite.extend(cases)
        path = self.root / filename
        ET.ElementTree(suite).write(path, encoding="utf-8")
        return path

    def run_converter(self, *args, check_only=False, expected=0):
        argv = ["--mapping", str(self.mapping)]
        if not check_only:
            argv += ["--output-dir", str(self.output)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = converter.main(argv + list(map(str, args)))
        self.assertEqual(status, expected, stderr.getvalue())
        self.assertNotIn("PRIVATE", stdout.getvalue() + stderr.getvalue())
        if check_only or expected != 0:
            self.assertFalse(self.output.exists())
        return json.loads(stdout.getvalue()) if stdout.getvalue() else None

    def test_dry_run_and_prepared_bundle_match_uploader(self):
        downstream = self.report("report_polarion.xml", testcase("PTP", "failure", [
            ("polarion-testcase-id", "OCP-37056")]))
        eco = self.report("report_testrun.xml", testcase("ACC200", "failure"), testcase(NMD))
        nmd = self.report("junit_nmd_report.xml", testcase(NMD))
        cnf = self.report("junit_test-result.xml", testcase("[It] " + SRIOV, "failure"),
                          testcase("[It] " + DPDK.replace("dpdk", "[dpdk]", 1), "failure"))
        metal = self.report("junit-report.xml", testcase("[BeforeSuite]"),
                            testcase("[It] PRIVATE-MetalLB", "skipped"))
        original = {p: p.read_bytes() for p in self.root.iterdir()}
        args = ["--prepared", downstream, "--prepared", eco, nmd, cnf, metal]
        summary = self.run_converter(*args, check_only=True)
        self.assertEqual(original, {p: p.read_bytes() for p in self.root.iterdir()})
        self.assertEqual(summary, self.run_converter(*args))
        self.assertEqual(summary["totals"], dict(total=8, mapped=4, unmapped=3, ambiguous=0, duplicates=0,
                                                hooks=1, hook_failures=0, passed=2, failed=4, skipped=1, errors=0))
        self.assertEqual(summary["files"][eco.name]["unmapped"], 2)
        self.assertEqual(summary["issues"], [{"file": eco.name, "index": 1, "reason": "unmapped",
                                               "result": "failure"}])
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for source, data in original.items():
            self.assertEqual(source.read_bytes(), data)
            if source.suffix == ".xml":
                self.assertEqual((self.output / source.name).stat().st_mode & 0o777, 0o600)
        records, missing = uploader.read_reports(self.output, "OSE")
        outcomes = {r["case_id"]: r["result"] for r in records}
        self.assertEqual(outcomes, {"OCP-30033": "passed", "OCP-63492": "failed",
                                    "OCP-28079": "failed", "OCP-37056": "failed"})
        self.assertCountEqual([m["result"] for m in missing], ["passed", "failed", "skipped"])
        self.assertTrue(all(r["duration"] == 1.25 for r in records))
        self.assertTrue(all("original details" in r["comment"] for r in records if r["result"] == "failed"))

    def test_grouped_labels_prefix_and_existing_id_take_precedence(self):
        raw = self.report("cnf.xml", testcase("[It] IRQBalance [test_id:36150] [tier-0]", "skipped"),
                          testcase("[It] IRQBalance [tier-0, test_id: 86348, Serial]", "error"),
                          testcase("[It] [test_id:36150]", properties=[
                              ("polarion-testcase-id", "OCP-999"), ("polarion-testcase-project-id", "OTHER"),
                              ("polarion-parameter-x", "original"), ("unrelated", "preserved")]))
        self.run_converter(raw, expected=1)
        self.run_converter("--testcase-id-prefix", "OCP-", raw)
        rows, missing = uploader.read_reports(self.output, "OSE")
        self.assertFalse(missing)
        self.assertEqual([r["case_id"] for r in rows], ["OCP-36150", "OCP-86348", "OCP-999"])
        self.assertEqual([r["result"] for r in rows], ["blocked", "blocked", "passed"])
        self.assertIn("skipped:", rows[0]["comment"])
        self.assertIn("error:", rows[1]["comment"])
        self.assertEqual(rows[2]["project"], "OTHER")
        self.assertEqual(rows[2]["parameters"], {"x": "original"})
        self.assertIn('name="unrelated" value="preserved"', (self.output / raw.name).read_text())

    def test_parameterized_iterations_survive_without_exposing_values(self):
        values = ["SDN Pod to SDN Pod", "Host Pod to SDN Pod", "Host Pod to Host Pod", "PRIVATE-<&>"]
        cases = [testcase("[It] " + QOS + " " + json.dumps({"Connectivity": value})) for value in values]
        raw = self.report("qos.xml", *cases)
        summary = self.run_converter(raw)
        self.assertEqual(summary["totals"]["mapped"], len(values))
        rows, _ = uploader.read_reports(self.output, "OSE")
        self.assertEqual([row["case_id"] for row in rows], ["OCP-41036"] * len(values))
        self.assertEqual([row["parameters"]["Connectivity"] for row in rows], values)

    def test_explicit_id_parameters_and_project_override(self):
        case = testcase('[It] OTHER [test_id:444] {"Count":2,"Enabled":false}',
                        properties=[("polarion-testcase-id", "OCP-321")])
        self.run_converter("--project", "OTHER", self.report("raw.xml", case))
        rows, _ = uploader.read_reports(self.output, "OTHER")
        self.assertEqual(rows[0]["case_id"], "OCP-321")
        self.assertEqual(rows[0]["parameters"], {"Count": "2", "Enabled": "false"})

    def test_ambiguous_names_and_labels_never_guess_or_drop_a_failure(self):
        raw = self.report("cnf.xml", testcase(NMD), testcase("[It] " + AMBIGUOUS, "failure"),
                          testcase("[It] PRIVATE [test_id:3, test_id:4]", "error"))
        summary = self.run_converter("--testcase-id-prefix", "OCP-", raw)
        self.assertEqual(summary["totals"]["ambiguous"], 2)
        self.assertEqual([issue["index"] for issue in summary["issues"]], [2, 3])
        rows, missing = uploader.read_reports(self.output, "OSE")
        self.assertEqual(len(rows), 1)
        self.assertEqual([m["result"] for m in missing], ["failed", "error"])

    def test_duplicate_identity_across_reports_blocks_all_output(self):
        raw = self.report("cnf.xml", testcase("[It] [test_id:123]"))
        prepared = self.report("eco.xml", testcase("already mapped", properties=[
            ("polarion-testcase-id", "OCP-123")]))
        report = self.run_converter("--testcase-id-prefix", "OCP-", "--prepared", prepared, raw, expected=1)
        self.assertEqual(report["totals"]["duplicates"], 1)
        self.assertEqual(report["issues"][0]["first"], ["eco.xml", 1])
        self.assertEqual(report["issues"][0]["file"], "cnf.xml")

    def test_duplicates_use_project_and_parameter_values(self):
        first = testcase(QOS + ' {"Connectivity":"A","Mode":"B"}')
        second = testcase(QOS + ' {"Mode":"B","Connectivity":"A"}')
        report = self.run_converter(self.report("cnf.xml", first, second), expected=1)
        self.assertEqual(report["totals"]["duplicates"], 1)
        other = testcase(QOS + ' {"Mode":"B","Connectivity":"A"}',
                         properties=[("polarion-testcase-project-id", "OTHER")])
        self.run_converter(self.report("cnf.xml", first, other))
        rows, _ = uploader.read_reports(self.output, "OSE")
        self.assertEqual([row["project"] for row in rows], ["OSE", "OTHER"])

    def test_failed_suite_hooks_are_infrastructure_failures(self):
        for name, result in [("[BeforeSuite]", "failure"), ("[SynchronizedAfterSuite]", "error")]:
            with self.subTest(name=name):
                raw = self.report("suite.xml", testcase(name, result), testcase(NMD, "skipped"))
                summary = self.run_converter(raw, expected=1)
                self.assertEqual(summary["totals"]["hook_failures"], 1)
                self.assertEqual(summary["totals"]["skipped"], 1)
                self.assertEqual(summary["totals"]["failed"], 0)
                self.assertEqual(summary["issues"][0]["reason"], "failed suite hook")
        self.run_converter(self.report("suite.xml", testcase("[AfterSuite]")), expected=1)

    def test_malformed_metadata_is_rejected_before_writing_any_report(self):
        good = self.report("good.xml", testcase(NMD))
        conflict = testcase("PRIVATE", "failure")
        ET.SubElement(conflict, "skipped")
        invalid_time = testcase("PRIVATE")
        invalid_time.set("time", "NaN")
        for bad in [testcase('PRIVATE {"x":"1","x":"2"}'),
                    testcase(r'PRIVATE {"x":"\u0000"}'), testcase('PRIVATE {"x":{"key":"value"}}'),
                    testcase('PRIVATE {"x":"2"}', properties=[("polarion-parameter-x", "1")]),
                    testcase("PRIVATE [test_id:123invalid]"), testcase('PRIVATE {not JSON}'),
                    testcase("PRIVATE", properties=[("polarion-testcase-id", "A"),
                                                   ("polarion-testcase-id", "B")]),
                    invalid_time, conflict]:
            with self.subTest(case=bad.get("name")):
                self.run_converter(good, self.report("bad.xml", bad), expected=1)

    def test_bad_xml_doctype_and_invalid_mapping_never_print_contents(self):
        raw = self.root / "raw.xml"
        for document in ["<broken PRIVATE", "<testsuite/>", "<other><testcase/></other>",
                         '<!DOCTYPE testsuite [<!ENTITY s "PRIVATE">]><testsuite><testcase/></testsuite>']:
            raw.write_bytes(document.encode("utf-16"))
            self.run_converter(raw, expected=1)
        self.report("raw.xml", testcase(NMD))
        for invalid in ["---\nPRIVATE: [", "- Test_id: PRIVATE\n  Test_name: PRIVATE", "- {}"]:
            self.mapping.write_text(invalid)
            self.run_converter(raw, expected=1)

    def test_reused_path_and_same_input_basename_are_rejected(self):
        raw = self.report("suite.xml", testcase(NMD))
        self.run_converter(raw, raw, expected=1)
        self.output.mkdir()
        sentinel = self.output / "original.xml"
        sentinel.write_text("preserve")
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(converter.main(["--mapping", str(self.mapping), "--output-dir",
                                             str(self.output), str(raw)]), 1)
        self.assertEqual(list(self.output.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(), "preserve")

    def test_failed_write_does_not_publish_a_partial_bundle(self):
        raw = self.report("suite.xml", testcase(NMD))
        before = set(self.root.iterdir())
        with mock.patch.object(ET.ElementTree, "write", side_effect=OSError("PRIVATE")):
            self.run_converter(raw, expected=1)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_all_unmapped_rows_and_nested_suites_are_retained_for_review(self):
        raw = self.root / "metal.xml"
        raw.write_text('<testsuites><testsuite><testcase name="A"><failure/></testcase></testsuite>'
                       '<testsuite><testcase name="B"><skipped/></testcase></testsuite></testsuites>')
        summary = self.run_converter(raw)
        self.assertEqual(summary["totals"]["unmapped"], 2)
        cases = ET.parse(self.output / raw.name).findall(".//testcase")
        self.assertEqual([c.get("name") for c in cases], ["A", "B"])
        self.assertIsNotNone(cases[0].find("failure"))
        self.assertIsNotNone(cases[1].find("skipped"))
        with self.assertRaisesRegex(uploader.UploadError, "No mapped XML"):
            uploader.read_reports(self.output, "OSE")


if __name__ == "__main__":
    unittest.main()
