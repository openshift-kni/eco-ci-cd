#!/usr/bin/env python3
"""Merge separated SNO CNF integration runs without double-counting skips."""

import argparse
import copy
import xml.etree.ElementTree as ET
from pathlib import Path


FEATURE = "[multinetworkpolicy]"
SUITE = "CNF Features e2e integration tests"


def load_suites(path: Path) -> list[ET.Element]:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if sum(suite.get("name") == SUITE for suite in suites) != 1:
        raise ValueError(f"{path}: expected exactly one {SUITE} suite")
    return suites


def select_cases(suite: ET.Element, include_feature: bool) -> ET.Element:
    selected = copy.deepcopy(suite)
    for case in list(selected.findall("testcase")):
        if (FEATURE in case.get("name", "")) != include_feature:
            selected.remove(case)
    cases = selected.findall("testcase")
    selected.set("tests", str(len(cases)))
    for result, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
        selected.set(result, str(sum(case.find(tag) is not None for case in cases)))
    return selected


def merge(feature_path: Path, remaining_path: Path, output_path: Path) -> None:
    feature_suites = load_suites(feature_path)
    if len(feature_suites) != 1:
        raise ValueError(f"{feature_path}: focused run contains unexpected external suites")
    feature = select_cases(feature_suites[0], True)
    remaining_suites = load_suites(remaining_path)
    remaining = next(suite for suite in remaining_suites if suite.get("name") == SUITE)
    remaining = select_cases(remaining, False)
    if not feature.findall("testcase") or not remaining.findall("testcase"):
        raise ValueError("Both the MultiNetworkPolicy and remaining suites must contain test cases")
    # An upstream filter failure must not silently turn a selected feature into skips.
    if all(case.find("skipped") is not None for case in feature.findall("testcase")):
        raise ValueError("All selected MultiNetworkPolicy cases were skipped")
    root = ET.Element("testsuites")
    root.append(feature)
    for suite in remaining_suites:
        root.append(remaining if suite is not None and suite.get("name") == SUITE else suite)
    for field in ("tests", "failures", "errors"):
        root.set(field, str(sum(int(suite.get(field, "0")) for suite in root)))
    root.set("time", str(sum(float(suite.get("time", "0")) for suite in root)))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(root)
    ET.ElementTree(root).write(output_path, encoding="utf-8", xml_declaration=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feature", type=Path, required=True)
    parser.add_argument("--remaining", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    merge(args.feature, args.remaining, args.output)


if __name__ == "__main__":
    main()
