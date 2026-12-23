#!/usr/bin/env python3
"""Upload mapped results from Polarion JUnit XML using the Polarion REST API.

This does not convert raw JUnit or infer Polarion case IDs. A run is published
only after its records and parameters have been read back and verified. Failed
attempts may leave a partial server-side run. Inspect those before retrying.
Both verified states return zero and print the compact delivery receipt as JSON.
Use --token-stdin from Ansible; standalone callers may use POLARION_TOKEN.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
from urllib import error, parse, request
import xml.etree.ElementTree as ET


class UploadError(Exception):
    """A safe diagnostic that contains neither credentials nor response bodies."""


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new_url):
        raise error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)


class NoDoctype(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise UploadError("XML document type declarations are not accepted")


def identifier(value):
    if (not isinstance(value, str) or not value.strip()
            or value in (".", "..")
            or any(c in value for c in "/\\?#")
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise UploadError("Invalid Polarion identifier")
    return value


def read_reports(directory, project, testcase_id_prefix=""):
    """Validate the entire input set before making any HTTP requests."""
    if testcase_id_prefix:
        identifier(testcase_id_prefix)
    directory = Path(directory)
    if not directory.is_dir():
        raise UploadError("Reports directory does not exist")
    records = []
    unmapped = []
    seen = set()
    for path in sorted(directory.glob("*.xml")):
        try:
            root = ET.parse(path, parser=ET.XMLParser(target=NoDoctype())).getroot()
        except (ET.ParseError, OSError, ValueError):
            raise UploadError("Cannot read a valid XML report") from None
        if root.tag not in ("testsuite", "testsuites"):
            raise UploadError("XML report root must be testsuite or testsuites")
        cases = list(root.iter("testcase"))
        if not cases:
            raise UploadError("An XML report contains no test cases")
        for index, case in enumerate(cases, start=1):
            properties = {}
            for prop in case.findall("./properties/property"):
                name = prop.get("name", "")
                if name in ("polarion-testcase-id", "polarion-testcase-project-id") or name.startswith("polarion-parameter-"):
                    if name in properties or prop.get("value") is None:
                        raise UploadError("Missing or duplicate Polarion property value")
                    properties[name] = prop.get("value")
            case_project = identifier(properties.get("polarion-testcase-project-id", project))
            parameters = {}
            for name, value in properties.items():
                if name.startswith("polarion-parameter-"):
                    parameter = name[len("polarion-parameter-"):]
                    if not parameter:
                        raise UploadError("Polarion parameter name is empty")
                    parameters[parameter] = value
            try:
                duration = float(case.get("time", "0"))
            except ValueError:
                raise UploadError("Invalid test duration") from None
            if not math.isfinite(duration) or duration < 0:
                raise UploadError("Invalid test duration")
            failed = case.find("failure") is not None
            blocked = case.find("error") is not None or case.find("skipped") is not None
            if failed and blocked:
                raise UploadError("A test case has conflicting result elements")
            # Prepared-only callers can bypass the converter's suite hook check.
            if re.match(r"^\[(?:Synchronized|Report)?(?:Before|After)Suite\](?:\s|$)", case.get("name", "")):
                if failed or case.find("error") is not None:
                    raise UploadError("A test suite setup or teardown failed")
                continue
            if not properties.get("polarion-testcase-id", "").strip():
                # Keep original JUnit outcomes for the private mapping review.
                result = ("failed" if failed else "error" if case.find("error") is not None
                          else "skipped" if blocked else "passed")
                unmapped.append({"file": path.name, "testcase_index": index,
                                 "name": case.get("name", ""), "result": result})
                continue
            case_id = identifier(properties.get("polarion-testcase-id"))
            if case_id.isdigit():
                if not testcase_id_prefix:
                    raise UploadError("Numeric testcase IDs require an explicit --testcase-id-prefix")
                case_id = identifier(testcase_id_prefix + case_id)
            identity = (case_project, case_id, tuple(sorted(parameters.items())))
            if identity in seen:
                raise UploadError("Duplicate Polarion case and parameters across input reports")
            seen.add(identity)
            diagnostics = []
            for outcome in case:
                if outcome.tag in ("failure", "error", "skipped"):
                    details = [outcome.get("message", "").strip(), "".join(outcome.itertext()).strip()]
                    diagnostics.append(outcome.tag + ": " + "\n".join(v for v in details if v))
            records.append({"project": case_project, "case_id": case_id,
                            "parameters": parameters, "duration": duration,
                            "comment": "\n\n".join(diagnostics),
                            "result": "failed" if failed else "blocked" if blocked else "passed"})
    if not records:
        raise UploadError("No mapped XML test results were found")
    return records, unmapped


def normalize_url(value):
    try:
        parts = parse.urlsplit(value)
        parts.port  # Validate a supplied port before constructing HTTP requests.
    except ValueError:
        raise UploadError("Invalid Polarion URL") from None
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment
            or any(c.isspace() or ord(c) < 32 for c in value)
            or "\\" in value or "%" in parts.netloc):
        raise UploadError("Polarion URL must use HTTPS without credentials, query or fragment")
    decoded_path = parse.unquote(parts.path)
    if (not parts.path.rstrip("/").endswith("/polarion")
            or any(part in (".", "..") for part in decoded_path.split("/"))):
        raise UploadError("Invalid Polarion URL path")
    return parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


class PolarionClient:
    def __init__(self, url, token, timeout=60, ca_file=None):
        self.base = normalize_url(url)
        self.api = self.base + "/rest/v1/"
        self.token = token
        self.timeout = timeout
        self.opener = request.build_opener(
            NoRedirect(), request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file or None)))

    def request(self, method, url, payload=None, expected=200, missing_ok=False):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = request.Request(url, data=body, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                if response.status != expected:
                    raise UploadError("Polarion returned an unexpected HTTP status")
                result = json.load(response)
        except error.HTTPError as exc:
            exc.close()
            if missing_ok and exc.code == 404:
                return None
            raise UploadError("Polarion HTTP request failed (status {})".format(exc.code)) from None
        except (error.URLError, OSError, TimeoutError):
            raise UploadError("Polarion connection or TLS request failed; no automatic retry") from None
        except (ValueError, UnicodeError):
            raise UploadError("Polarion returned invalid JSON") from None
        if not isinstance(result, dict):
            raise UploadError("Polarion returned an invalid response")
        return result

    def collection(self, path, resource):
        fields_key = "fields[{}]".format(resource)
        fields = {"testrecords": "result,duration", "testparameters": "name,value"}[resource]
        url = self.api + path
        seen = set()
        items = []
        while url:
            parts = parse.urlsplit(url)
            # The API omits fields by default. Keep the required selection even
            # when a server's next link contains only its pagination cursor.
            query = [(key, value) for key, value in parse.parse_qsl(parts.query)
                     if key not in (fields_key, "page[size]")]
            query.extend([(fields_key, fields), ("page[size]", "100")])
            url = parse.urlunsplit(parts._replace(query=parse.urlencode(query)))
            base = parse.urlsplit(self.api)
            decoded_path = parse.unquote(parts.path)
            if (parts.scheme != base.scheme or parts.netloc != base.netloc
                    or parts.username is not None or parts.fragment
                    or not decoded_path.startswith(parse.unquote(base.path))
                    or any(p in (".", "..") for p in decoded_path.split("/"))
                    or "\\" in decoded_path or url in seen):
                raise UploadError("Unsafe or cyclic Polarion pagination link")
            seen.add(url)
            result = self.request("GET", url)
            data = result.get("data")
            if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                raise UploadError("Polarion returned an invalid collection")
            items.extend(data)
            links = result.get("links", {})
            if not isinstance(links, dict):
                raise UploadError("Polarion returned invalid pagination")
            next_url = links.get("next")
            if next_url is not None and not isinstance(next_url, str):
                raise UploadError("Polarion returned invalid pagination")
            url = parse.urljoin(url, next_url) if next_url else None
        return items


def resource_path(*parts):
    return "/".join(parse.quote(part, safe="") for part in parts)


def record_identity(item, run_prefix):
    record_id = item.get("id")
    if item.get("type") != "testrecords" or not isinstance(record_id, str):
        raise UploadError("Polarion returned an invalid test record")
    parts = record_id.split("/")
    if (len(parts) != 5 or parts[:2] != run_prefix
            or not parts[4].isdigit()):
        raise UploadError("Polarion returned an unexpected test record identity")
    identifier(parts[2])
    identifier(parts[3])
    return parts


def upload(client, args, records, attempt_file, attempt):
    runs_path = resource_path("projects", args.project, "testruns")
    run_path = runs_path + "/" + resource_path(args.run_id)
    if client.request("GET", client.api + run_path, missing_ok=True) is not None:
        raise UploadError("Test run already exists; refusing to overwrite or retry it")
    attributes = {"id": args.run_id, "title": args.title,
                  "selectTestCasesBy": "automatedProcess"}
    if attempt.get("unmapped_count"):
        attributes["title"] += " [INCOMPLETE: {} unmapped]".format(attempt["unmapped_count"])
    if args.build:
        attributes["build"] = args.build
    # Once creation may be attempted, keep the checkpoint even if the response
    # is lost. Only the user can reconcile an ambiguous attempt before retrying.
    attempt["state"] = "creation_requested"
    write_receipt(attempt_file, attempt)
    response = client.request("POST", client.api + runs_path, {"data": [{
        "type": "testruns", "attributes": attributes,
        "relationships": {"template": {"data": {
            "type": "testruns", "id": args.project + "/" + args.template_id}}}}]}, expected=201)
    data = response.get("data")
    if (not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict)
            or data[0].get("type") != "testruns" or not isinstance(data[0].get("id"), str)):
        raise UploadError("Polarion did not confirm one created test run")
    parts = data[0]["id"].split("/")
    if len(parts) != 2 or parts[0] != args.project:
        raise UploadError("Polarion returned an unexpected created test run identity")
    actual_run_id = identifier(parts[1])
    run_url = (client.base + "/#/project/" + parse.quote(args.project, safe="")
               + "/testrun?" + parse.urlencode({"id": actual_run_id}))
    attempt.update(state="created", test_run_id=actual_run_id, url=run_url)
    write_receipt(attempt_file, attempt)
    # Generated-ID mode can override the requested ID. The create response is
    # authoritative for every subsequent request and for the published URL.
    run_path = resource_path("projects", args.project, "testruns", actual_run_id)
    records_path = run_path + "/testrecords"
    if client.collection(records_path, "testrecords"):
        raise UploadError("Template created a nonempty test run; no records were uploaded")
    expected = {}
    executed = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    for record in records:
        attributes = {"result": record["result"], "duration": record["duration"], "executed": executed}
        if record["comment"]:
            attributes["comment"] = {"type": "text/plain", "value": record["comment"]}
        response = client.request("POST", client.api + records_path, {"data": [{
            "type": "testrecords", "attributes": attributes,
            "relationships": {"testCase": {"data": {"type": "workitems",
                "id": record["project"] + "/" + record["case_id"]}}}}]}, expected=201)
        data = response.get("data")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise UploadError("Polarion did not confirm one created test record")
        parts = record_identity(data[0], [args.project, actual_run_id])
        if parts[2:4] != [record["project"], record["case_id"]] or data[0]["id"] in expected:
            raise UploadError("Polarion returned an unexpected or duplicate created record")
        expected[data[0]["id"]] = record
        if record["parameters"]:
            parameters_path = records_path + "/" + resource_path(*parts[2:]) + "/testparameters"
            client.request("POST", client.api + parameters_path, {"data": [
                {"type": "testparameters", "attributes": {"name": name, "value": value}}
                for name, value in sorted(record["parameters"].items())]}, expected=201)
    confirmed = client.collection(records_path, "testrecords")
    for item in confirmed:
        record_identity(item, [args.project, actual_run_id])
    if Counter(item.get("id") for item in confirmed) != Counter(expected.keys()):
        raise UploadError("Read-back did not confirm the exact set of uploaded test records")
    for item in confirmed:
        parts = record_identity(item, [args.project, actual_run_id])
        record = expected[item["id"]]
        attributes = item.get("attributes")
        if not isinstance(attributes, dict) or attributes.get("result") != record["result"]:
            raise UploadError("Read-back did not confirm a test result")
        duration = attributes.get("duration")
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isclose(duration, record["duration"], rel_tol=1e-6, abs_tol=1e-6)):
            raise UploadError("Read-back did not confirm a test duration")
        parameters_path = records_path + "/" + resource_path(*parts[2:]) + "/testparameters"
        parameters = client.collection(parameters_path, "testparameters")
        actual = []
        for parameter in parameters:
            attrs = parameter.get("attributes", {})
            if (parameter.get("type") != "testparameters"
                    or not isinstance(attrs, dict)
                    or not isinstance(attrs.get("name"), str)
                    or not isinstance(attrs.get("value", ""), str)):
                raise UploadError("Polarion returned an invalid parameter")
            # Polarion omits empty strings even when their fields are selected.
            actual.append((attrs["name"], attrs.get("value", "")))
        if Counter(actual) != Counter(record["parameters"].items()):
            raise UploadError("Read-back did not confirm test parameters")
    return {"build_id": args.build_id, "requested_run_id": args.run_id,
            "test_run_id": actual_run_id, "project": args.project,
            "record_count": len(records), "url": run_url}


def write_receipt(path, receipt):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".polarion-receipt-", delete=False) as output:
            temporary = output.name
            json.dump(receipt, output, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("url", "project", "template-id", "run-id", "build-id", "title", "reports-dir", "receipt-file"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--build", default="", help="Optional tested OCP build metadata")
    parser.add_argument("--ca-file")
    parser.add_argument("--timeout", default="60")
    parser.add_argument("--testcase-id-prefix", default="", help="Explicit prefix for numeric testcase IDs only")
    parser.add_argument("--token-stdin", action="store_true", help="Read the token from standard input instead of the environment")
    args = parser.parse_args(argv)
    attempt_reserved = False
    attempt = {}
    try:
        receipt_path = Path(args.receipt_file)
        attempt_file = Path(str(receipt_path) + ".attempt.json")
        attempt = {"build_id": args.build_id, "requested_run_id": args.run_id,
                   "project": args.project, "state": "preparing"}
        # Claim ownership before touching a prior receipt or making any request.
        # O_EXCL also protects against concurrent invocations using this path.
        try:
            descriptor = os.open(attempt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise UploadError("An upload attempt is already recorded; inspect it before retrying") from None
        attempt_reserved = True
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(attempt, output, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        receipt_path.unlink(missing_ok=True)
        normalize_url(args.url)
        for value in (args.project, args.template_id, args.run_id):
            identifier(value)
        if not args.build_id.isascii() or not args.build_id.isdigit() or not args.title.strip():
            raise UploadError("A numeric Prow build ID and a nonempty title are required")
        try:
            timeout = float(args.timeout)
        except ValueError:
            raise UploadError("Timeout must be a positive number") from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise UploadError("Timeout must be a positive number")
        token = sys.stdin.read().rstrip("\r\n") if args.token_stdin else os.environ.get("POLARION_TOKEN", "")
        if not token.strip() or any(c.isspace() or ord(c) < 32 for c in token):
            raise UploadError("Polarion authentication token is missing or invalid")
        records, unmapped = read_reports(args.reports_dir, args.project, args.testcase_id_prefix)
        if unmapped:
            attempt.update(unmapped_count=len(unmapped), unmapped=unmapped)
        client = PolarionClient(args.url, token, timeout, args.ca_file)
        receipt = upload(client, args, records, attempt_file, attempt)
        # Only verified deliveries get a receipt. Keep names and diagnostics
        # in the private checkpoint, never in the summary shared with CI.
        receipt.update(state="incomplete" if unmapped else "confirmed",
                       unmapped_count=len(unmapped),
                       unmapped_failure_count=sum(case["result"] in ("failed", "error") for case in unmapped))
        attempt.update(receipt)
        write_receipt(attempt_file, attempt)
        write_receipt(receipt_path, receipt)
    except UploadError as exc:
        print("Polarion upload failed: {}. No confirmed receipt was written.".format(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError):
        print("Polarion upload failed: local file, TLS configuration or response error. "
              "No confirmed receipt was written.", file=sys.stderr)
        return 1
    finally:
        if attempt_reserved and attempt.get("state") == "preparing":
            # Validation and read-only preflight failures cannot have created a
            # run. Release only this invocation's claim; preserve uncertain ones.
            try:
                attempt_file.unlink()
            except OSError:
                pass  # Retaining the checkpoint safely blocks another attempt.
    if unmapped:
        print("WARNING: Polarion coverage incomplete. {} verified, {} unmapped. "
              "Of the unmapped cases, {} failed or had errors.".format(
                  len(records), len(unmapped), receipt["unmapped_failure_count"]), file=sys.stderr)
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
