#!/usr/bin/env python3
"""Offline contracts: HTTP is faked; the local Ansible check blocks networking."""

import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib import error, parse

import yaml


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "upload-polarion-report.py"
PLAYBOOK = SCRIPT.parents[1] / "playbooks" / "upload-polarion-report.yaml"
SPEC = importlib.util.spec_from_file_location("upload_polarion_report", SCRIPT)
uploader = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(uploader)


def testcase(case_id="CASE-1", outcome="", parameters="", project=""):
    project_property = ('<property name="polarion-testcase-project-id" value="{}"/>'.format(project)
                        if project else "")
    return ('<testcase name="a test" time="1.25"><properties>'
            '<property name="polarion-testcase-id" value="{}"/>{}{}'
            '</properties>{}</testcase>').format(case_id, project_property, parameters, outcome)


class Response(io.BytesIO):
    def __init__(self, payload, status=200):
        super().__init__(json.dumps(payload).encode())
        self.status = status


class FakePolarion:
    """Small stateful server fake, independent of the helper's parsed records."""

    def __init__(self):
        self.requests = []
        self.records = []
        self.parameters = {}
        self.exists = False
        self.nonempty_template = False
        self.readback = None
        self.next_link = None
        self.fail_record = None
        self.failure = None
        self.parameter_mismatch = False
        self.returned_identity = None
        self.page_size = 100
        self.generated_id = None
        self.actual_run_id = "prow-123"
        self.creation_response = None
        self.disconnect_after_create = False

    def open(self, req, timeout):
        body = json.loads(req.data) if req.data is not None else None
        method = req.get_method()
        self.requests.append((method, req.full_url, body, dict(req.header_items()), timeout))
        path = parse.urlsplit(req.full_url).path
        if self.failure:
            raise self.failure
        if path.endswith("/testruns/prow-123") and method == "GET":
            if self.exists:
                return Response({"data": {"type": "testruns", "id": "OSE/prow-123"}})
            raise error.HTTPError(req.full_url, 404, "not found", {}, None)
        if path.endswith("/testruns") and method == "POST":
            self.exists = True
            self.actual_run_id = self.generated_id or body["data"][0]["attributes"]["id"]
            if self.disconnect_after_create:
                raise error.URLError("SECRET: server accepted creation before disconnecting")
            response = self.creation_response
            if response is None:
                response = {"data": [{"type": "testruns", "id": "OSE/" + self.actual_run_id}]}
            return Response(response, 201)
        if "/testrecords" in path:
            expected = "/polarion/rest/v1/projects/OSE/testruns/" + parse.quote(self.actual_run_id, safe="") + "/testrecords"
            if path != expected and not path.startswith(expected + "/"):
                raise AssertionError("Record request did not use the actual created run ID")
        if path.endswith("/testrecords") and method == "POST":
            if self.fail_record is not None and len(self.records) == self.fail_record:
                raise error.HTTPError(req.full_url, 503, "secret server diagnostic", {}, io.BytesIO(b"SECRET"))
            item = copy.deepcopy(body["data"][0])
            case = item["relationships"]["testCase"]["data"]["id"]
            iteration = sum(r["relationships"]["testCase"]["data"]["id"] == case for r in self.records)
            item["id"] = self.returned_identity or "OSE/{}/{}/{}".format(self.actual_run_id, case, iteration)
            self.records.append(item)
            return Response({"data": [{"type": "testrecords", "id": item["id"]}]}, 201)
        if path.endswith("/testrecords") and method == "GET":
            if not self.records and self.nonempty_template:
                return Response({"data": [{"type": "testrecords", "id": "template-record"}]})
            data = copy.deepcopy(self.records)
            if data and self.readback:
                data = self.readback(data)
            query = parse.parse_qs(parse.urlsplit(req.full_url).query)
            offset = int(query.get("offset", [0])[0])
            page = data[offset:offset + self.page_size]
            result = {"data": page}
            if offset + self.page_size < len(data):
                result["links"] = {"next": path + "?offset=" + str(offset + self.page_size)}
            if self.next_link:
                result["links"] = {"next": self.next_link}
            return Response(result)
        if path.endswith("/testparameters"):
            if method == "POST":
                self.parameters[path] = copy.deepcopy(body["data"])
                return Response({"data": copy.deepcopy(body["data"])}, 201)
            params = copy.deepcopy(self.parameters.get(path, []))
            for parameter in params:
                if parameter["attributes"].get("value") == "":
                    parameter["attributes"].pop("value")
            if self.parameter_mismatch and params:
                params[0]["attributes"]["value"] = "incorrect"
            return Response({"data": params})
        raise AssertionError("Unexpected fake HTTP request: {} {}".format(method, path))


class UploadTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="polarion-uploader-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.receipt = self.root / "receipt.json"
        self.checkpoint = Path(str(self.receipt) + ".attempt.json")
        self.server = FakePolarion()
        self.write_report(testcase())
        self.argv = ["--url", "https://polarion.example/polarion", "--project", "OSE",
                     "--template-id", "template", "--run-id", "prow-123", "--build-id", "123",
                     "--title", "Network tests", "--reports-dir", str(self.reports),
                     "--receipt-file", str(self.receipt)]
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()

    def write_report(self, content, name="mapped.xml", wrapped=False):
        document = "<testsuite>" + content + "</testsuite>"
        if wrapped:
            document = "<testsuites>" + document + "</testsuites>"
        (self.reports / name).write_text(document, encoding="utf-8")

    def run_upload(self, extra=None):
        with mock.patch.object(uploader.request, "build_opener", return_value=self.server), \
                mock.patch.dict(uploader.os.environ, {"POLARION_TOKEN": "SECRET"}), \
                contextlib.redirect_stdout(self.stdout), contextlib.redirect_stderr(self.stderr):
            return uploader.main(self.argv + (extra or []))

    def assert_failed(self):
        self.assertEqual(self.run_upload(), 1)
        self.assertFalse(self.receipt.exists())
        self.assertNotIn("SECRET", self.stderr.getvalue())
        self.assertNotIn("https://", self.stderr.getvalue())
        self.assertNotIn("Confirmed", self.stdout.getvalue())

    def test_success_preserves_results_parameters_and_current_build(self):
        parameter = '<property name="polarion-parameter-mode" value="a&amp;b"/>'
        self.write_report(testcase("CASE-1", parameters=parameter, project="OTHER")
                          + testcase("CASE-2", '<failure message="assertion failed">trace details</failure>')
                          + testcase("CASE-3", '<skipped message="dependency unavailable"/>')
                          + testcase("CASE-4", '<error>setup failed</error>'), wrapped=True)
        originals = {p.name: p.read_bytes() for p in self.reports.iterdir()}
        self.receipt.write_text('{"url":"stale"}')
        self.assertEqual(self.run_upload(["--build", "v5.0.3", "--timeout", "7", "--ca-file", ""]), 0)
        self.assertEqual([r["attributes"]["result"] for r in self.server.records],
                         ["passed", "failed", "blocked", "blocked"])
        self.assertEqual(self.server.records[0]["relationships"]["testCase"]["data"],
                         {"type": "workitems", "id": "OTHER/CASE-1"})
        self.assertNotIn("comment", self.server.records[0]["attributes"])
        self.assertEqual([r["attributes"]["comment"] for r in self.server.records[1:]], [
            {"type": "text/plain", "value": "failure: assertion failed\ntrace details"},
            {"type": "text/plain", "value": "skipped: dependency unavailable"},
            {"type": "text/plain", "value": "error: setup failed"}])
        for record in self.server.records:
            self.assertEqual(record["attributes"]["duration"], 1.25)
            self.assertRegex(record["attributes"]["executed"], r"^\d{4}-\d{2}-\d{2}T.*Z$")
        creation = self.server.requests[1][2]["data"][0]
        self.assertEqual(creation["attributes"], {"id": "prow-123", "title": "Network tests",
                                                  "selectTestCasesBy": "automatedProcess", "build": "v5.0.3"})
        self.assertEqual(creation["relationships"]["template"]["data"]["id"], "OSE/template")
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt["build_id"], "123")
        self.assertEqual(receipt["test_run_id"], "prow-123")
        self.assertEqual(receipt["requested_run_id"], "prow-123")
        self.assertEqual(receipt["record_count"], 4)
        self.assertEqual(receipt["state"], "confirmed")
        self.assertEqual(receipt["unmapped_count"], 0)
        self.assertEqual(receipt["unmapped_failure_count"], 0)
        self.assertEqual(json.loads(self.stdout.getvalue()), receipt)
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual(receipt["url"], "https://polarion.example/polarion/#/project/OSE/testrun?id=prow-123")
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(originals, {p.name: p.read_bytes() for p in self.reports.iterdir()})
        self.assertTrue(all(call[3]["Authorization"] == "Bearer SECRET" for call in self.server.requests))
        self.assertTrue(all(call[4] == 7 for call in self.server.requests))
        self.assertNotIn("SECRET", self.stdout.getvalue())

    def test_mixed_network_report_verifies_mapped_results_and_blocks_replay(self):
        self.server.generated_id = "20261215-generated"
        passed = "Intel Accelerator ACC200 node should show acc200 resource"
        failed = "Intel Accelerator ACC200 validation of acc200 resource"
        cases = [testcase("OCP-1", "<failure/>"), testcase("OCP-2", "<skipped/>"),
                 '<testcase name="{}"/>'.format(passed),
                 '<testcase name="{}"><failure>PRIVATE-DETAIL</failure></testcase>'.format(failed)]
        cases.extend(testcase("OCP-{}".format(i)) for i in range(3, 307))
        self.write_report("".join(cases), wrapped=True)
        source = self.reports / "mapped.xml"
        original = source.read_bytes()
        self.receipt.write_text("stale")
        self.assertEqual(self.run_upload(), 0)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(len(self.server.records), 306)
        self.assertEqual([r["attributes"]["result"] for r in self.server.records[:3]],
                         ["failed", "blocked", "passed"])
        self.assertEqual(self.server.requests[1][2]["data"][0]["attributes"]["title"],
                         "Network tests [INCOMPLETE: 2 unmapped]")
        receipt_bytes = self.receipt.read_bytes()
        receipt = json.loads(receipt_bytes)
        self.assertEqual(json.loads(self.stdout.getvalue()), receipt)
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("unmapped", receipt)
        self.assertNotIn("ACC200", self.stdout.getvalue() + self.stderr.getvalue())
        self.assertNotIn("PRIVATE-DETAIL", self.stdout.getvalue() + self.stderr.getvalue())
        self.assertEqual(receipt["unmapped_failure_count"], 1)
        self.assertEqual(self.stderr.getvalue().strip(),
                         "WARNING: Polarion coverage incomplete. 306 verified, 2 unmapped. "
                         "Of the unmapped cases, 1 failed or had errors.")
        saved = self.checkpoint.read_text()
        self.assertEqual(self.checkpoint.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("PRIVATE-DETAIL", saved)
        self.assertNotIn("SECRET", saved)
        attempt = json.loads(saved)
        self.assertEqual(attempt["state"], "incomplete")
        self.assertEqual(receipt, {k: v for k, v in attempt.items() if k != "unmapped"})
        self.assertEqual(attempt["record_count"], 306)
        self.assertEqual(attempt["unmapped_count"], 2)
        self.assertEqual(attempt["build_id"], "123")
        self.assertEqual(attempt["requested_run_id"], "prow-123")
        self.assertEqual(attempt["test_run_id"], self.server.generated_id)
        self.assertEqual(attempt["url"], "https://polarion.example/polarion/#/project/OSE/testrun?id="
                         + self.server.generated_id)
        self.assertEqual(attempt["unmapped"], [
            {"file": "mapped.xml", "testcase_index": 3, "name": passed, "result": "passed"},
            {"file": "mapped.xml", "testcase_index": 4, "name": failed, "result": "failed"}])
        before_retry = len(self.server.requests)
        self.assertEqual(self.run_upload(), 1)
        self.assertEqual(self.receipt.read_bytes(), receipt_bytes)
        self.assertEqual(len(self.server.requests), before_retry)
        self.assertEqual(self.checkpoint.read_text(), saved)

    def test_blank_ids_keep_skipped_and_error_outcomes_in_another_file(self):
        self.write_report(testcase("", "<skipped/>") + testcase("  ", "<error/>"), name="other.xml")
        self.assertEqual(self.run_upload(), 0)
        self.assertEqual(json.loads(self.receipt.read_text())["unmapped_failure_count"], 1)
        self.assertEqual(len(self.server.records), 1)
        self.assertEqual(json.loads(self.checkpoint.read_text())["unmapped"], [
            {"file": "other.xml", "testcase_index": 1, "name": "a test", "result": "skipped"},
            {"file": "other.xml", "testcase_index": 2, "name": "a test", "result": "error"}])

    def test_failed_setup_in_prepared_input_is_fatal_before_http(self):
        for name, outcome in [("[BeforeSuite]", "failure"), ("[SynchronizedAfterSuite]", "error")]:
            with self.subTest(hook=name):
                self.write_report(testcase() + '<testcase name="{}"><{}/></testcase>'.format(name, outcome))
                self.assert_failed()
                self.assertFalse(self.checkpoint.exists())
                self.assertEqual(self.server.requests, [])

    def test_unmapped_cases_do_not_hide_failed_verification(self):
        self.write_report(testcase() + "<testcase/>")
        self.server.readback = lambda rows: []
        self.assert_failed()
        self.assertNotIn("coverage incomplete", self.stderr.getvalue())
        self.assertEqual(self.stdout.getvalue(), "")
        attempt = json.loads(self.checkpoint.read_text())
        self.assertEqual(attempt["state"], "created")
        self.assertEqual(attempt["unmapped_count"], 1)
        self.assertNotIn("record_count", attempt)

    def test_distinct_parameters_create_iterations_and_paginated_readback(self):
        self.write_report("".join(testcase(parameters='<property name="polarion-parameter-mode" value="{}"/>'.format(v))
                                  for v in ("one", "two", "three", "")))
        self.server.page_size = 1
        self.assertEqual(self.run_upload(), 0)
        self.assertEqual([r["id"].split("/")[-1] for r in self.server.records], ["0", "1", "2", "3"])
        self.assertEqual(len(self.server.parameters), 4)
        for method, url, _, _, _ in self.server.requests:
            if method == "GET" and parse.urlsplit(url).path.endswith("/testrecords"):
                query = parse.parse_qs(parse.urlsplit(url).query)
                self.assertEqual(query["fields[testrecords]"], ["result,duration"])
                self.assertEqual(query["page[size]"], ["100"])

    def test_stdin_token_overrides_environment_and_is_never_printed(self):
        with mock.patch.object(uploader.sys, "stdin", io.StringIO("STDIN-SECRET\n")):
            self.assertEqual(self.run_upload(["--token-stdin"]), 0)
        self.assertTrue(all(call[3]["Authorization"] == "Bearer STDIN-SECRET" for call in self.server.requests))
        self.assertNotIn("STDIN-SECRET", self.stdout.getvalue() + self.stderr.getvalue())
        for token in ("", " \n", "STDIN-SECRET\nsecond-line"):
            # Each loop iteration represents an independent, reviewed attempt.
            self.checkpoint.unlink(missing_ok=True)
            self.server = FakePolarion()
            self.receipt.write_text("stale")
            with mock.patch.object(uploader.sys, "stdin", io.StringIO(token)):
                self.assertEqual(self.run_upload(["--token-stdin"]), 1)
            self.assertFalse(self.receipt.exists())
            self.assertEqual(self.server.requests, [])
            self.assertNotIn("STDIN-SECRET", self.stderr.getvalue())

    def test_invalid_input_and_duplicates_fail_before_http_and_remove_stale_receipt(self):
        invalid = ["<testcase/>", testcase(case_id=""), testcase() + testcase(),
                   testcase() + '<testcase time="NaN"/>',
                   testcase() + '<testcase><failure/><error/></testcase>',
                   testcase() + "<testcase/>" + testcase(),
                   testcase() + testcase(case_id="invalid/id"),
                   testcase(parameters='<property name="polarion-testcase-id" value="CASE-2"/>'),
                   testcase(parameters='<property name="polarion-parameter-x"/>'),
                   testcase(outcome="<failure/><skipped/>"), testcase().replace('time="1.25"', 'time="NaN"')]
        for content in invalid:
            with self.subTest(content=content):
                self.write_report(content)
                self.receipt.write_text("stale")
                self.assert_failed()
                self.assertEqual(self.server.requests, [])
                self.assertFalse(self.checkpoint.exists())
        self.write_report(testcase())
        self.write_report(testcase(), name="alternate.xml")
        self.assert_failed()
        self.assertEqual(self.server.requests, [])

    def test_invalid_empty_and_doctype_xml_are_rejected(self):
        documents = ["<broken", "<testsuite/>", "<unrelated/>",
                     '<!DOCTYPE testsuite [<!ENTITY x "value">]><testsuite/>',
                     '<!DOCTYPE testsuite SYSTEM "file:///not-read"><testsuite/>']
        for document in documents:
            for encoding in ("utf-8", "utf-16"):
                with self.subTest(document=document, encoding=encoding):
                    (self.reports / "mapped.xml").write_bytes(document.encode(encoding))
                    self.assert_failed()
                    self.assertEqual(self.server.requests, [])

    def test_existing_run_and_nonempty_template_are_not_modified(self):
        self.server.exists = True
        self.assert_failed()
        self.assertEqual([r[0] for r in self.server.requests], ["GET"])
        self.checkpoint.unlink(missing_ok=True)
        self.server = FakePolarion()
        self.server.nonempty_template = True
        self.assert_failed()
        self.assertEqual(sum(r[0] == "POST" for r in self.server.requests), 1)

    def test_http_failure_and_timeouts_are_sanitized_without_retry(self):
        for failure in (TimeoutError("SECRET"), error.URLError("SECRET"),
                        error.HTTPError("https://SECRET", 401, "SECRET", {}, io.BytesIO(b"SECRET"))):
            with self.subTest(failure=type(failure).__name__):
                self.checkpoint.unlink(missing_ok=True)
                self.server = FakePolarion()
                self.server.failure = failure
                self.receipt.write_text("stale")
                self.assert_failed()
                self.assertEqual(len(self.server.requests), 1)
                self.assertFalse(self.checkpoint.exists())

    def test_partial_upload_and_wrong_record_identity_have_no_receipt(self):
        self.write_report(testcase() + testcase("CASE-2"))
        self.server.fail_record = 1
        self.assert_failed()
        self.assertEqual(len(self.server.records), 1)
        self.assertEqual(sum(r[0] == "POST" and r[1].endswith("/testrecords") for r in self.server.requests), 2)
        for identity in ("OTHER/run/OSE/CASE-1/0", "OSE/prow-123/OSE/OTHER/0", "invalid"):
            self.checkpoint.unlink(missing_ok=True)
            self.server = FakePolarion()
            self.server.returned_identity = identity
            self.assert_failed()

    def test_missing_extra_duplicate_or_changed_readback_fails(self):
        mutations = [lambda rows: [], lambda rows: rows + rows,
                     lambda rows: [dict(rows[0], id="OSE/prow-123/OSE/EXTRA/0")],
                     lambda rows: [dict(rows[0], attributes={"result": "failed"})],
                     lambda rows: [dict(rows[0], attributes={"result": "passed", "duration": 100})],
                     lambda rows: [dict(rows[0], attributes=None)],
                     lambda rows: [dict(rows[0], id=[])]]
        for mutation in mutations:
            self.checkpoint.unlink(missing_ok=True)
            self.server = FakePolarion()
            self.server.readback = mutation
            self.assert_failed()

    def test_parameter_readback_must_match(self):
        self.write_report(testcase(parameters='<property name="polarion-parameter-x" value="expected"/>'))
        self.server.parameter_mismatch = True
        self.assert_failed()

    def test_untrusted_and_cyclic_pagination_never_receives_token(self):
        links = ["https://attacker.example/rest/v1/testrecords", "http://polarion.example/polarion/rest/v1/a",
                 "https://user@polarion.example/polarion/rest/v1/a", "/outside", "/polarion/rest/v1/%2e%2e/outside",
                 "https://polarion.example/polarion/rest/v1/projects/OSE/testruns/prow-123/testrecords?" +
                 parse.urlencode({"page[size]": 100, "fields[testrecords]": "@all"})]
        for link in links:
            self.checkpoint.unlink(missing_ok=True)
            self.server = FakePolarion()
            self.server.next_link = link
            self.assert_failed()
            self.assertEqual(len(self.server.requests), 3)

    def test_url_validation_rejects_credentials_and_non_https(self):
        for url in ("http://polarion.example/polarion", "https://user:SECRET@polarion.example/polarion",
                    "https://polarion.example/polarion?token=SECRET", "https://polarion.example/#fragment",
                    "https://polarion.example/../polarion", "https://polarion.example:bad/polarion",
                    "https://polarion.example/other"):
            self.receipt.write_text("stale")
            with mock.patch.object(uploader.request, "build_opener", side_effect=AssertionError("HTTP initialized")):
                with contextlib.redirect_stderr(self.stderr):
                    self.assertEqual(uploader.main(self.argv + ["--url", url]), 1)
            self.assertFalse(self.receipt.exists())

    def test_transport_validates_certificates_and_disables_redirects(self):
        client = uploader.PolarionClient("https://polarion.example/polarion", "SECRET")
        https = next(h for h in client.opener.handlers if isinstance(h, uploader.request.HTTPSHandler))
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(https._context.check_hostname)
        handler = next(h for h in client.opener.handlers if isinstance(h, uploader.NoRedirect))
        for status in (301, 302, 303, 307, 308):
            with self.assertRaises(error.HTTPError) as caught:
                handler.redirect_request(uploader.request.Request(client.api), None, status, "redirect", {}, "https://other")
            caught.exception.close()

    def test_numeric_ids_need_explicit_prefix_and_normalized_duplicates_fail(self):
        self.write_report(testcase("12345"))
        self.assert_failed()
        self.assertEqual(self.server.requests, [])
        for case_id in ("12345", "OCP-12345"):
            self.checkpoint.unlink(missing_ok=True)
            self.server = FakePolarion()
            self.write_report(testcase(case_id))
            self.assertEqual(self.run_upload(["--testcase-id-prefix", "OCP-"]), 0)
            relationship = self.server.records[0]["relationships"]["testCase"]["data"]
            self.assertEqual(relationship["id"], "OSE/OCP-12345")
        self.checkpoint.unlink(missing_ok=True)
        self.server = FakePolarion()
        self.write_report(testcase("12345") + testcase("OCP-12345"))
        self.assertEqual(self.run_upload(["--testcase-id-prefix", "OCP-"]), 1)
        self.assertEqual(self.server.requests, [])
        self.assertFalse(self.receipt.exists())
        self.write_report(testcase("12345"))
        self.assertEqual(self.run_upload(["--testcase-id-prefix", "OSE/OCP-"]), 1)
        self.assertEqual(self.server.requests, [])
        self.assertNotIn("SECRET", self.stderr.getvalue())

    def test_generated_run_id_drives_requests_receipt_and_confirmed_checkpoint(self):
        self.server.generated_id = "20261213-generated-42"
        self.write_report(testcase(parameters='<property name="polarion-parameter-mode" value="network"/>'))
        self.assertEqual(self.run_upload(), 0)
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt["requested_run_id"], "prow-123")
        self.assertEqual(receipt["test_run_id"], self.server.generated_id)
        expected_url = "https://polarion.example/polarion/#/project/OSE/testrun?id=" + self.server.generated_id
        self.assertEqual(receipt["url"], expected_url)
        record_requests = [url for _, url, _, _, _ in self.server.requests if "/testrecords" in url]
        self.assertTrue(record_requests)
        self.assertTrue(any("/testparameters" in url for url in record_requests))
        self.assertTrue(all("/testruns/20261213-generated-42/testrecords" in url for url in record_requests))
        checkpoint = json.loads(self.checkpoint.read_text())
        self.assertEqual(checkpoint["state"], "confirmed")
        self.assertEqual(checkpoint["build_id"], "123")
        self.assertEqual(checkpoint["project"], "OSE")
        self.assertEqual(checkpoint["requested_run_id"], "prow-123")
        self.assertEqual(checkpoint["test_run_id"], self.server.generated_id)
        self.assertEqual(checkpoint["url"], expected_url)
        self.assertEqual(self.checkpoint.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("SECRET", self.checkpoint.read_text())

    def test_malformed_create_response_keeps_attempt_and_never_uploads_records(self):
        malformed = [
            {"data": []}, {"data": None}, {"data": {}},
            {"data": [{"type": "testruns", "id": "OSE/one"}, {"type": "testruns", "id": "OSE/two"}]},
            {"data": [{"type": "workitems", "id": "OSE/wrong-type"}]},
            {"data": [{"type": "testruns", "id": "OTHER/wrong-project"}]},
            {"data": [{"type": "testruns", "id": "OSE/.."}]},
            {"data": [{"type": "testruns", "id": "OSE/run/extra"}]},
            {"data": [{"type": "testruns"}]},
        ]
        for response in malformed:
            with self.subTest(response=response):
                self.checkpoint.unlink(missing_ok=True)
                self.server = FakePolarion()
                self.server.creation_response = response
                self.assert_failed()
                self.assertEqual([method for method, _, _, _, _ in self.server.requests], ["GET", "POST"])
                self.assertEqual(self.server.records, [])
                checkpoint = json.loads(self.checkpoint.read_text())
                self.assertEqual(checkpoint["state"], "creation_requested")
                self.assertNotIn("test_run_id", checkpoint)
                self.assertNotIn("url", checkpoint)
                self.assertEqual(self.checkpoint.stat().st_mode & 0o777, 0o600)
                self.assertNotIn("SECRET", self.checkpoint.read_text())

    def test_ambiguous_creation_is_reserved_before_post_and_blocks_retry(self):
        self.server.generated_id = "created-before-disconnect"
        self.server.disconnect_after_create = True
        original_open = self.server.open

        def inspect_reservation(req, timeout):
            if req.get_method() == "POST" and req.full_url.endswith("/testruns"):
                checkpoint = json.loads(self.checkpoint.read_text())
                self.assertEqual(checkpoint["state"], "creation_requested")
                self.assertEqual(checkpoint["requested_run_id"], "prow-123")
                self.assertEqual(checkpoint["build_id"], "123")
                self.assertEqual(checkpoint["project"], "OSE")
                self.assertEqual(self.checkpoint.stat().st_mode & 0o777, 0o600)
            return original_open(req, timeout)

        with mock.patch.object(self.server, "open", side_effect=inspect_reservation):
            self.assert_failed()
        self.assertTrue(self.server.exists)
        self.assertEqual([method for method, _, _, _, _ in self.server.requests], ["GET", "POST"])
        checkpoint_bytes = self.checkpoint.read_bytes()
        request_count = len(self.server.requests)
        self.assert_failed()
        self.assertEqual(len(self.server.requests), request_count)
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint_bytes)
        self.assertIn("An upload attempt is already recorded; inspect it before retrying", self.stderr.getvalue())
        self.assertNotIn(b"SECRET", checkpoint_bytes)

    def test_existing_checkpoint_preserves_success_receipt_without_http(self):
        self.assertEqual(self.run_upload(), 0)
        receipt_bytes = self.receipt.read_bytes()
        checkpoint_bytes = self.checkpoint.read_bytes()
        request_count = len(self.server.requests)
        self.assertEqual(self.run_upload(), 1)
        self.assertEqual(len(self.server.requests), request_count)
        self.assertEqual(self.receipt.read_bytes(), receipt_bytes)
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint_bytes)
        self.assertIn("An upload attempt is already recorded; inspect it before retrying", self.stderr.getvalue())

    def test_checkpoint_reserved_by_another_attempt_is_not_overwritten(self):
        original_open = uploader.os.open
        competing_checkpoint = b'{"state":"creation_requested","requested_run_id":"another-attempt"}'
        original_receipt = b'{"build_id":"123","test_run_id":"previous-confirmed-run"}'
        self.receipt.write_bytes(original_receipt)

        def competing_reservation(path, flags, mode=0o777, **kwargs):
            if os.fspath(path) == str(self.checkpoint) and flags & os.O_EXCL:
                descriptor = original_open(path, flags, 0o600, **kwargs)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(competing_checkpoint)
                raise FileExistsError("Another uploader reserved the checkpoint")
            return original_open(path, flags, mode, **kwargs)

        with mock.patch.object(uploader.os, "open", side_effect=competing_reservation):
            self.assertEqual(self.run_upload(), 1)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.checkpoint.read_bytes(), competing_checkpoint)
        self.assertEqual(self.receipt.read_bytes(), original_receipt)
        self.assertFalse(self.server.exists)

    def test_nonempty_generated_run_retains_actual_identity_for_inspection(self):
        self.server.generated_id = "generated-with-template-records"
        self.server.nonempty_template = True
        original_open = self.server.open

        def inspect_created_checkpoint(req, timeout):
            if req.get_method() == "GET" and "/testrecords" in req.full_url:
                checkpoint = json.loads(self.checkpoint.read_text())
                self.assertEqual(checkpoint["state"], "created")
                self.assertEqual(checkpoint["test_run_id"], self.server.generated_id)
            return original_open(req, timeout)

        with mock.patch.object(self.server, "open", side_effect=inspect_created_checkpoint):
            self.assert_failed()
        checkpoint = json.loads(self.checkpoint.read_text())
        self.assertEqual(checkpoint["state"], "created")
        self.assertEqual(checkpoint["requested_run_id"], "prow-123")
        self.assertEqual(checkpoint["test_run_id"], self.server.generated_id)
        self.assertTrue(checkpoint["url"].endswith("id=" + self.server.generated_id))
        self.assertEqual(self.checkpoint.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sum(method == "POST" for method, _, _, _, _ in self.server.requests), 1)
        self.assertEqual(self.server.records, [])


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is not installed")
class AnsibleVerboseLogTest(unittest.TestCase):
    def run_playbook(self, simulated_stderr=None, existing_confirmed_attempt=False, simulated_rc=1,
                     scenario="unmapped", keep_work_dir=False):
        with tempfile.TemporaryDirectory(prefix="polarion-ansible-test-") as temporary:
            root = Path(temporary)
            runtime = root / "runtime"
            runtime.mkdir()
            reports = root / "reports"
            reports.mkdir()
            shared = root / "shared"
            shared.mkdir()
            share = shared / "polarion-delivery-123.json"
            share.write_text('{"build_id":"123","url":"stale"}')
            receipt = root / "polarion-123.json"
            prepared = reports / "prepared.xml"
            prepared.write_text("<testsuite>" + (testcase() if scenario != "unmapped" else
                                '<testcase name="unmapped"/>') + "</testsuite>")
            inputs = {"polarion_reports_dir": str(reports)}
            convert = scenario in ("incomplete", "bad_setup", "duplicate", "readback")
            if convert:
                mapping = root / "case mapping.yaml"
                mapping.write_text('- Test_id: OCP-30033\n  Test_name: ["network metrics"]\n')
                raw = root / "raw results.xml"
                cases = ('<testcase name="[It] network metrics"/>'
                         '<testcase name="[It] test [tier-0, test_id:63492]"><failure/></testcase>'
                         '<testcase name="PRIVATE-UNMAPPED"><failure>PRIVATE-DIAGNOSTIC</failure></testcase>'
                         '<testcase name="PRIVATE-SKIP"><skipped/></testcase>')
                if scenario == "bad_setup":
                    cases += '<testcase name="[BeforeSuite]"><error/></testcase>'
                if scenario == "duplicate":
                    cases += testcase()
                raw.write_text("<testsuite>" + cases + "</testsuite>")
                inputs = {"polarion_mapping_file": str(mapping), "polarion_testcase_id_prefix": "OCP-",
                          "polarion_prepared_files": [str(prepared)], "polarion_junit_files": [str(raw)]}
            elif simulated_stderr is None:
                receipt.write_text('{"build_id":"123","url":"stale"}')
            checkpoint = Path(str(receipt) + ".attempt.json")
            if existing_confirmed_attempt:
                receipt.write_text(json.dumps({"build_id": "123", "test_run_id": "confirmed-run",
                                               "url": "https://polarion.invalid/polarion/#/project/OSE/testrun?id=confirmed-run"}))
                checkpoint.write_text(json.dumps({"state": "confirmed", "build_id": "123",
                                                  "requested_run_id": "prow-123", "test_run_id": "confirmed-run"}))
                checkpoint.chmod(0o600)
                original_receipt = receipt.read_bytes()
                original_checkpoint = checkpoint.read_bytes()
            started = root / "uploader-started.json"
            network_attempt = root / "network-attempt"
            wrapper = root / "offline-python.py"
            execution = (
                "from urllib import request\n"
                "fake = runpy.run_path(" + repr(str(Path(__file__).resolve())) + ")['FakePolarion']()\n"
                "fake.generated_id = 'server-567'\n"
                "request.build_opener = lambda *args: fake\n"
                "if " + repr(scenario == "readback") + ":\n"
                "    fake.readback = lambda rows: []\n"
                "sys.argv = sys.argv[1:]\n"
                "runpy.run_path(str(script), run_name='__main__')\n")
            invalid_receipt = scenario in ("wrong_build", "private_receipt")
            if invalid_receipt:
                spoof = {"build_id": "999" if scenario == "wrong_build" else "123",
                         "requested_run_id": "prow-123", "test_run_id": "server-567",
                         "url": "https://polarion.invalid/polarion/#/project/OSE/testrun?id=server-567",
                         "project": "OSE", "state": "confirmed", "record_count": 1,
                         "unmapped_count": 0, "unmapped_failure_count": 0}
                if scenario == "private_receipt":
                    spoof["unmapped"] = [{"name": "PRIVATE-RECEIPT"}]
                execution = "print(" + repr(json.dumps(spoof)) + ")\n"
            if simulated_stderr is not None:
                # Exercise the real Ansible command and rescue with a helper
                # failure, without contacting Polarion to manufacture one.
                execution = "sys.stderr.write(" + repr(simulated_stderr + "\n") + ")\nsys.exit({})\n".format(simulated_rc)
            wrapper.write_text(
                "import json, os, runpy, sys\n"
                "from pathlib import Path\n"
                "def deny_network(event, args):\n"
                "    if event.startswith('socket.'):\n"
                "        Path(" + repr(str(network_attempt)) + ").write_text(event)\n"
                "        raise RuntimeError('Network disabled in offline test')\n"
                "sys.addaudithook(deny_network)\n"
                "script = Path(sys.argv[1])\n"
                "if script.name == 'convert-junit-to-polarion.py':\n"
                "    assert '--token-stdin' not in sys.argv and 'POLARION_TOKEN' not in os.environ\n"
                "    assert (script.parent / 'test_id_mapping.yaml').stat().st_mode & 0o777 == 0o600\n"
                "    sys.argv = sys.argv[1:]\n"
                "    runpy.run_path(str(script), run_name='__main__')\n"
                "Path(" + repr(str(started)) + ").write_text(json.dumps({\n"
                "    'path': str(script), 'file_mode': script.stat().st_mode & 0o777,\n"
                "    'directory_mode': script.parent.stat().st_mode & 0o777}))\n"
                + execution)
            binary_dir = root / "bin"
            binary_dir.mkdir()
            shim = binary_dir / "python3"
            shim.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable)
                            + " -B " + shlex.quote(str(wrapper)) + ' "$@"\n')
            shim.chmod(0o700)
            config = root / "ansible.cfg"
            config.write_text("[defaults]\nlocal_tmp = " + str(runtime / "controller")
                              + "\nremote_tmp = " + str(runtime / "remote")
                              + "\nretry_files_enabled = False\nnocows = True\n")
            token = "OFFLINE-POLARION-TOKEN-MUST-NOT-APPEAR"
            variables = root / "variables.json"
            variables.write_text(json.dumps({
                "ansible_python_interpreter": sys.executable,
                "polarion_url": "https://polarion.invalid/polarion", "polarion_token": token,
                "polarion_template_id": "template", "polarion_title": "Offline regression",
                "polarion_build_id": "123", "polarion_receipt_file": str(receipt),
                **({"polarion_keep_work_dir": True} if keep_work_dir else {}), **inputs}))
            variables.chmod(0o600)
            environment = {key: value for key, value in os.environ.items() if not key.startswith("ANSIBLE_")}
            environment.pop("POLARION_TOKEN", None)
            environment.update({"ANSIBLE_CONFIG": str(config), "ANSIBLE_FORCE_COLOR": "0",
                                "SHARED_DIR": str(shared), "BUILD_ID": "123",
                                "TMPDIR": str(runtime), "PYTHONDONTWRITEBYTECODE": "1",
                                "PATH": str(binary_dir) + os.pathsep + os.environ.get("PATH", "")})
            result = subprocess.run([
                shutil.which("ansible-playbook"), "-i", "bastion,", "-c", "local", "-vvv",
                str(PLAYBOOK), "--extra-vars", "@" + str(variables)], cwd=root, env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, check=False)
            output = result.stdout
            self.assertNotIn(token, output)
            self.assertNotIn("PRIVATE-", output)
            self.assertFalse(network_attempt.exists())
            # Receipt validation runs after the work directory has been cleaned up.
            retained = keep_work_dir and result.returncode != 0 and not invalid_receipt
            if not retained:
                self.assertEqual(list(runtime.rglob("upload-polarion-report.py")), [])
                self.assertEqual(list(runtime.rglob("convert-junit-to-polarion.py")), [])
                self.assertEqual(list(runtime.rglob("test_id_mapping.yaml")), [])
                self.assertEqual(list(runtime.rglob("*.xml")), [])
            if convert:
                self.assertTrue(raw.is_file() and mapping.is_file() and prepared.is_file())
            if scenario in ("confirmed", "incomplete"):
                self.assertEqual(result.returncode, 0, "\n".join(
                    line[:300] for line in output.splitlines() if "TASK [" in line or "ERROR" in line))
                delivery = json.loads(receipt.read_text())
                self.assertEqual(delivery["state"], scenario)
                self.assertEqual(delivery["build_id"], "123")
                self.assertEqual(delivery["url"], "https://polarion.invalid/polarion/#/project/OSE/testrun?id=server-567")
                self.assertEqual(json.loads(share.read_text()), delivery)
                self.assertEqual(share.stat().st_mode & 0o777, 0o600)
                self.assertNotIn("unmapped", delivery)
                self.assertNotIn("PRIVATE-", share.read_text())
                self.assertNotIn(token, share.read_text())
                attempt = json.loads(checkpoint.read_text())
                self.assertEqual(attempt["state"], scenario)
                if convert:
                    self.assertEqual(delivery["record_count"], 3)
                    self.assertEqual(delivery["unmapped_count"], 2)
                    self.assertEqual(delivery["unmapped_failure_count"], 1)
                    self.assertEqual(attempt["unmapped"][0]["name"], "PRIVATE-UNMAPPED")
                else:
                    self.assertEqual(delivery["record_count"], 1)
                    self.assertEqual(delivery["unmapped_count"], 0)
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(share.exists())
                if invalid_receipt:
                    self.assertIn("Verify the receipt belongs to this build", output)
                    self.assertNotIn("WARNING: Polarion coverage incomplete", output)
                    return output
                if scenario in ("bad_setup", "duplicate"):
                    self.assertIn("Polarion preparation failed", output)
                    self.assertFalse(started.exists())
                    self.assertFalse(receipt.exists() or checkpoint.exists())
                    return output
                self.assertIn("Polarion delivery for prow-123 was not confirmed", output)
                self.assertIn("censored", output)
                self.assertIn("no_log: true", output)
                if existing_confirmed_attempt:
                    self.assertEqual(receipt.read_bytes(), original_receipt)
                    self.assertEqual(checkpoint.read_bytes(), original_checkpoint)
                elif scenario == "readback":
                    self.assertFalse(receipt.exists())
                    self.assertEqual(json.loads(checkpoint.read_text())["state"], "created")
                else:
                    self.assertFalse(receipt.exists())
                    self.assertFalse(checkpoint.exists())
            self.assertTrue(started.exists(), "The real uploader command did not run")
            execution = json.loads(started.read_text())
            helper = Path(execution["path"])
            self.assertIn(runtime, helper.parents)
            self.assertEqual(execution["file_mode"], 0o700)
            self.assertEqual(execution["directory_mode"], 0o700)
            self.assertEqual(helper.parent.exists(), retained)
            if retained:
                self.assertIn("Kept " + str(helper.parent), output)
                if convert:
                    reports_dir = helper.parent / "reports"
                    for path in (helper.parent / "test_id_mapping.yaml",
                                 reports_dir / raw.name, reports_dir / prepared.name):
                        self.assertTrue(path.is_file(), path)
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            else:
                self.assertEqual(list(runtime.rglob("upload-polarion-report.py")), [])
            return output

    def test_stdin_token_stays_private_and_failed_upload_cleans_up(self):
        output = self.run_playbook()
        self.assertIn("Reason: No mapped XML test results were found.", output)
        self.assertIn("Command exit status: 1.", output)

    def test_verified_incomplete_conversion_warns_and_exports_only_the_receipt(self):
        output = self.run_playbook(scenario="incomplete")
        self.assertIn("WARNING: Polarion coverage incomplete. Verified 3 mapped results.", output)
        self.assertIn("2 unmapped. Of the unmapped cases, 1 failed or had errors.", output)
        self.assertIn("polarion-123.json.attempt.json", output)
        self.assertIn("Do not repeat this upload.", output)
        self.assertNotIn("Polarion delivery for prow-123 was not confirmed", output)

    def test_prepared_directory_still_succeeds_without_conversion(self):
        output = self.run_playbook(scenario="confirmed")
        self.assertNotIn("WARNING: Polarion coverage incomplete", output)

    def test_failed_setup_and_duplicate_block_upload_and_clear_stale_export(self):
        for scenario in ("bad_setup", "duplicate"):
            with self.subTest(scenario=scenario):
                self.run_playbook(scenario=scenario)

    def test_failed_readback_cannot_export_a_partial_result(self):
        output = self.run_playbook(scenario="readback")
        self.assertIn("Read-back did not confirm the exact set", output)
        self.assertNotIn("WARNING: Polarion coverage incomplete", output)

    def test_exit_zero_with_another_builds_receipt_is_not_exported(self):
        output = self.run_playbook(scenario="wrong_build")
        self.assertIn("Invalid Polarion receipt. Inspect the attempt before retrying.", output)

    def test_unexpected_receipt_field_is_neither_logged_nor_exported(self):
        output = self.run_playbook(scenario="private_receipt")
        self.assertIn("Invalid Polarion receipt. Inspect the attempt before retrying.", output)

    def test_failed_readback_keeps_converted_reports_when_requested(self):
        self.run_playbook(scenario="readback", keep_work_dir=True)

    def test_work_directory_is_kept_only_for_a_requested_failure(self):
        self.run_playbook(keep_work_dir=True)
        self.run_playbook(scenario="confirmed", keep_work_dir=True)
        self.run_playbook(scenario="incomplete", keep_work_dir=True)

    def test_legacy_incomplete_stderr_alone_is_never_accepted(self):
        message = "Polarion reporting incomplete: 306 verified, 2 unmapped."
        output = self.run_playbook(message, simulated_rc=3)
        self.assertIn("Unrecognized uploader failure", output)

    def test_known_http_status_is_visible_without_uncensoring_command(self):
        output = self.run_playbook(
            "Polarion upload failed: Polarion HTTP request failed (status 403). "
            "No confirmed receipt was written.")
        self.assertIn("Reason: Polarion HTTP request failed (status 403).", output)
        self.assertIn("Command exit status: 1.", output)

    def test_confirmed_checkpoint_preserves_receipt_on_real_helper_refusal(self):
        output = self.run_playbook(existing_confirmed_attempt=True)
        self.assertIn("Reason: An upload attempt is already recorded; inspect it before retrying.", output)
        self.assertIn("Command exit status: 1.", output)

    def test_unexpected_diagnostics_remain_hidden_even_inside_valid_wrapper(self):
        private_detail = "PRIVATE-DIAGNOSTIC-MUST-NOT-APPEAR"
        unexpected = [
            "Polarion upload failed: {}. No confirmed receipt was written.".format(private_detail),
            "Polarion upload failed: Polarion HTTP request failed (status 403) {}. "
            "No confirmed receipt was written.".format(private_detail),
            "Polarion upload failed: Invalid Polarion identifier. "
            "No confirmed receipt was written.\n{}".format(private_detail),
        ]
        for stderr in unexpected:
            with self.subTest(stderr=stderr):
                output = self.run_playbook(stderr)
                self.assertNotIn(private_detail, output)
                self.assertIn("Reason: Unrecognized uploader failure; details remain hidden.", output)
                self.assertIn("Command exit status: 1.", output)


class DiagnosticAllowlistTest(unittest.TestCase):
    """Keep the playbook's allowlist and the helper's diagnostics in step.

    An unlisted diagnostic is not a leak, but it reaches the operator as
    "Unrecognized uploader failure", so a new message must be listed too.
    """

    # Reported through the rescue's HTTP status branch, not as a literal entry.
    FORMATTED = "Polarion HTTP request failed (status {})"
    # Printed by the helper's catch-all handler instead of raised as UploadError.
    GENERIC = "local file, TLS configuration or response error"

    @classmethod
    def find_var(cls, node, name):
        """Return a task or play variable from anywhere in the playbook."""
        if isinstance(node, dict):
            if isinstance(node.get("vars"), dict) and name in node["vars"]:
                return node["vars"][name]
            node = node.values()
        if isinstance(node, (list, type({}.values()))):
            for item in node:
                found = cls.find_var(item, name)
                if found is not None:
                    return found
        return None

    def setUp(self):
        self.source = SCRIPT.read_text(encoding="utf-8")
        self.playbook = PLAYBOOK.read_text(encoding="utf-8")
        self.raised = set(re.findall(r'UploadError\(\s*"([^"]+)"', self.source))
        self.assertTrue(self.raised, "no helper diagnostics were found")
        allowed = self.find_var(yaml.safe_load(self.playbook), "polarion_known_upload_errors")
        self.assertIsInstance(allowed, list, "polarion_known_upload_errors is missing")
        self.allowed = set(allowed)
        self.assertEqual(len(self.allowed), len(allowed), "duplicate allowlist entries")

    def test_every_raised_diagnostic_stays_visible(self):
        self.assertEqual(
            self.raised - self.allowed - {self.FORMATTED}, set(),
            "add these helper diagnostics to polarion_known_upload_errors")

    def test_the_allowlist_has_no_stale_entries(self):
        self.assertEqual(
            self.allowed - self.raised - {self.GENERIC}, set(),
            "these entries no longer match any helper diagnostic")

    def test_both_documented_exceptions_are_still_handled(self):
        self.assertIn(self.FORMATTED, self.raised)
        # A literal entry could never match the formatted message.
        self.assertNotIn(self.FORMATTED, self.allowed)
        self.assertIn("status ([1-5][0-9]{2})", self.playbook)
        self.assertIn(self.GENERIC, self.source)
        self.assertIn(self.GENERIC, self.allowed)


if __name__ == "__main__":
    unittest.main()
