#!/usr/bin/env python3
"""Classify a Deployment Types Ginkgo JUnit report as passed, failed or errored.

Exits 0 and prints 0 (all tests passed) or 1 (at least one test failed).
Exits non-zero with a descriptive message when the report reflects a suite
setup/teardown error, an aborted test, an execution error, or a mismatch
between the runner exit code and the recorded test results.
"""

import argparse
import sys
import xml.etree.ElementTree as ET


def _parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", help="Path to the Ginkgo JUnit XML report.")
    parser.add_argument("runner_rc", type=int, help="Exit code of the test runner process.")
    return parser.parse_args()


def _load_root(path):
    try:
        return ET.parse(path).getroot()
    except ET.ParseError as exc:
        sys.exit(f"Cannot parse {path}: {exc}")
    except OSError as exc:
        sys.exit(f"Cannot read {path}: {exc}")


def classify(junit_path, runner_rc):
    """Return 0 (passed) or 1 (failed), or exit non-zero on suite errors."""
    root = _load_root(junit_path)

    if root.tag not in ("testsuite", "testsuites"):
        sys.exit(f"Unexpected JUnit root element '{root.tag}'; expected testsuite or testsuites.")

    all_cases = list(root.iter("testcase"))
    it_cases = [c for c in all_cases if c.get("name", "").startswith("[It] ")]

    if not any(c.find("skipped") is None for c in it_cases):
        sys.exit("Deployment Types did not execute any test cases.")

    suite_error = any(
        prop.get("name") == "SpecialSuiteFailureReason" and prop.get("value")
        for prop in root.iter("property")
    )
    execution_error = any(
        c.find("error") is not None
        or any(f.get("type") == "aborted" for f in c.findall("failure"))
        or (c not in it_cases and c.find("failure") is not None)
        for c in all_cases
    )
    if suite_error or execution_error:
        sys.exit("Deployment Types reported an execution or suite setup/teardown error.")

    failed = any(c.find("failure") is not None for c in it_cases)
    if runner_rc != 0 and not failed:
        sys.exit("Deployment Types runner failed without a matching JUnit test failure.")

    return int(failed)


def main():
    args = _parse_args()
    print(classify(args.junit, args.runner_rc))


if __name__ == "__main__":
    main()
