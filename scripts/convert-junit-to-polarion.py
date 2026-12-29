#!/usr/bin/env python3
r"""Prepare Polarion JUnit XML offline. Requires Python 3.9+ and PyYAML.

Example (omit --output-dir for a read-only check):
    python3 scripts/convert-junit-to-polarion.py \
        --mapping ../cnf-polarion/conf/test_id_mapping.yaml \
        --testcase-id-prefix OCP- --prepared report_testrun.xml \
        --prepared report_polarion.xml --output-dir prepared \
        junit_nmd_report.xml junit_test-result.xml junit-report.xml

Use one input per suite. Prepared files participate in duplicate checks but
their missing IDs are never inferred. A successful conversion can contain
unmapped and ambiguous cases. Both stay in the XML without a testcase ID.
The total includes suite hooks, while outcome counts exclude those hooks.
Failed hooks or duplicate executions block the entire output directory.
"""

import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import xml.etree.ElementTree as ET

import yaml


CASE_ID = "polarion-testcase-id"
CASE_PROJECT = "polarion-testcase-project-id"
PARAMETER = "polarion-parameter-"
SUITE_HOOK = re.compile(r"^\[(?:Synchronized|Report)?(?:Before|After)Suite\](?:\s|$)")


class ConversionError(Exception):
    """Safe diagnostic without XML, test parameters or YAML values."""


class NoDoctype(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ConversionError("XML document type declarations are not accepted")


def normalize(name):
    # Match cnf-polarion's format_test_case_name, including old Ginkgo aliases.
    name = name.lower().replace("&#39;", "'").replace("[it]", "")
    return re.sub(r"[, .:;\[\]]", "", name)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ConversionError("Invalid Polarion identifier")
    return value


def load_mapping(path):
    rows = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ConversionError("Expected a list of Polarion mappings")
    mapping = defaultdict(set)
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("Test_name"), list) or not row["Test_name"]:
            raise ConversionError("Invalid testcase mapping")
        case_id = identifier(row.get("Test_id"))
        for name in row["Test_name"]:
            if not isinstance(name, str) or not normalize(name):
                raise ConversionError("Invalid testcase alias")
            mapping[normalize(name)].add(case_id)
    return mapping


def unique_parameters(pairs):
    params = dict(pairs)
    if len(params) != len(pairs):
        raise ConversionError("Duplicate JSON parameter")
    return params


def split_parameters(name):
    # Ginkgo appends an object such as {"Connectivity":"Host Pod to Host Pod"}.
    match = re.search(r"\s+(\{.*\})\s*$", name, re.DOTALL)
    if not match:
        return name, {}
    try:
        params = json.loads(match[1], object_pairs_hook=unique_parameters)
    except ValueError:
        raise ConversionError("Invalid JSON testcase parameters") from None
    for key, value in params.items():
        if isinstance(value, (int, float)):
            # Polarion parameters are strings, including JSON booleans.
            params[key] = value = json.dumps(value, allow_nan=False)
        if not key.strip() or not isinstance(value, str):
            raise ConversionError("Expected flat, non-null testcase parameters")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", key + value):
            raise ConversionError("Invalid XML character in testcase parameters")
    return name[:match.start()].rstrip(), params


def candidates(name, mapping):
    # A Ginkgo label may be alone or share brackets with other labels.
    labels = [part.strip() for group in re.findall(r"\[([^\[\]]+)\]", name)
              for part in group.split(",") if re.match(r"\s*test_id\s*:", part)]
    if not labels:
        return mapping.get(normalize(name), set())
    matches = [re.fullmatch(r"test_id\s*:\s*([0-9]+)", label) for label in labels]
    if not all(matches):
        raise ConversionError("Malformed test_id label")
    return {match[1] for match in matches}


def map_case(case, mapping, args, prepared):
    props = {}
    for prop in case.findall("./properties/property"):
        key = prop.get("name", "")
        if key in (CASE_ID, CASE_PROJECT) or key.startswith(PARAMETER):
            if key in props or prop.get("value") is None or key == PARAMETER:
                raise ConversionError("Invalid or duplicate Polarion property")
            props[key] = prop

    def put(key, value):
        if key not in props:
            group = case.find("properties")
            if group is None:
                group = ET.SubElement(case, "properties")
            props[key] = ET.SubElement(group, "property", name=key)
        props[key].set("value", value)

    project = identifier(props[CASE_PROJECT].get("value")) if CASE_PROJECT in props else args.project
    case_id = props[CASE_ID].get("value", "") if CASE_ID in props else ""
    if not prepared:
        name, params = split_parameters(case.get("name", ""))
        for key, value in params.items():
            key = PARAMETER + key
            if key in props and props[key].get("value") != value:
                raise ConversionError("Conflicting testcase parameters")
            put(key, value)
        if not case_id.strip():
            ids = candidates(name, mapping)
            if len(ids) > 1:
                return "ambiguous", None
            case_id = next(iter(ids), "")

    if not case_id.strip():
        return "unmapped", None
    if case_id.isdigit():
        if not args.testcase_id_prefix:
            raise ConversionError("Numeric testcase IDs require --testcase-id-prefix")
        case_id = args.testcase_id_prefix + case_id
        if case_id.isdigit():
            raise ConversionError("The testcase ID prefix must produce a full Polarion ID")
    put(CASE_ID, identifier(case_id))
    parameters = tuple(sorted((k, p.get("value")) for k, p in props.items() if k.startswith(PARAMETER)))
    return "mapped", (project, case_id, parameters)


def outcome(case):
    duration = float(case.get("time", "0"))
    if not math.isfinite(duration) or duration < 0:
        raise ConversionError("Invalid testcase duration")
    results = [tag for tag in ("failure", "error", "skipped") if case.find(tag) is not None]
    if len(results) > 1:
        raise ConversionError("Conflicting testcase outcomes")
    return results[0] if results else "passed"


def convert(path, prepared, mapping, args, seen, issues):
    root = ET.parse(path, parser=ET.XMLParser(target=NoDoctype())).getroot()
    if root.tag not in ("testsuites", "testsuite"):
        raise ConversionError("Invalid JUnit root")
    counts = Counter(total=0, mapped=0, unmapped=0, ambiguous=0, duplicates=0,
                     hooks=0, hook_failures=0, passed=0, failed=0, errors=0, skipped=0)
    suite = ET.Element("testsuite", name=path.stem)
    for index, case in enumerate(root.iter("testcase"), 1):
        counts["total"] += 1
        result = outcome(case)
        if SUITE_HOOK.match(case.get("name", "")):
            counts["hooks"] += 1
            if result in ("failure", "error"):
                counts["hook_failures"] += 1
                issues.append({"file": path.name, "index": index, "reason": "failed suite hook"})
            continue

        counts[{"failure": "failed", "error": "errors"}.get(result, result)] += 1
        try:
            status, identity = map_case(case, mapping, args, prepared)
        except ConversionError as exc:
            raise ConversionError(f"{path.name}, testcase {index}: {exc}") from None
        if identity is not None:
            if identity in seen:
                status = "duplicates"
                issues.append({"file": path.name, "index": index, "reason": "duplicate",
                               "first": seen[identity]})
            else:
                seen[identity] = (path.name, index)
        # Limit diagnostics to source positions. Names and messages may be sensitive.
        if status == "ambiguous" or (status == "unmapped" and result in ("failure", "error")):
            issues.append({"file": path.name, "index": index, "reason": status, "result": result})
        counts[status] += 1
        suite.append(case)
    if not counts["total"]:
        raise ConversionError("An input report contains no testcases")
    return counts, suite


def write_reports(directory, reports):
    if os.path.lexists(directory):
        raise ConversionError("Output directory already exists, choose a new path")
    # A failed conversion must never leave a partially prepared set for upload.
    with tempfile.TemporaryDirectory(dir=directory.parent, prefix=".polarion-") as temp:
        for name, suite in reports.items():
            if len(suite):
                path = Path(temp) / name
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    ET.ElementTree(suite).write(stream, encoding="utf-8", xml_declaration=True)
        os.rename(temp, directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mapping", required=True, type=Path, help="cnf-polarion test_id_mapping.yaml")
    parser.add_argument("--testcase-id-prefix", default="", help="Prefix for numeric IDs, for example OCP-")
    parser.add_argument("--project", default="OSE", help="Default testcase project for duplicate checks")
    parser.add_argument("--prepared", action="append", type=Path, default=[], help="Prepared XML, repeat per file")
    parser.add_argument("--output-dir", type=Path, help="New directory for converted XML. Omit to check only")
    parser.add_argument("reports", nargs="+", type=Path, help="Raw JUnit XML files")
    args = parser.parse_args(argv)
    try:
        identifier(args.project)
        mapping = load_mapping(args.mapping)
        seen, reports, files, issues = {}, {}, {}, []
        totals = Counter()
        for path in args.prepared + args.reports:
            if path.suffix != ".xml" or path.name in files:
                raise ConversionError("Use distinct .xml input filenames")
            counts, suite = convert(path, path in args.prepared, mapping, args, seen, issues)
            files[path.name] = counts
            reports[path.name] = suite
            totals.update(counts)
        print(json.dumps({"files": files, "totals": totals, "issues": issues}, indent=2))
        if totals["duplicates"] or totals["hook_failures"]:
            raise ConversionError("Duplicate executions or failed suite hooks prevent preparing reports")
        if totals["total"] == totals["hooks"]:
            raise ConversionError("No test results outside suite hooks")
        if args.output_dir:
            write_reports(args.output_dir, reports)
    except ConversionError as exc:
        print(f"Conversion failed: {exc}.", file=sys.stderr)
        return 1
    except (OSError, ValueError, LookupError, ET.ParseError, yaml.YAMLError, RecursionError):
        print("Conversion failed: check the input files, format and output path.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
