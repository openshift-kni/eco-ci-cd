"""Check SCTP worker flags emitted by the SNO CNF test runner."""

import unittest
from pathlib import Path

from jinja2 import Environment


TEMPLATES = Path(__file__).resolve().parents[1] / "playbooks/cnf/templates"


class CnfSctpWorkerFlagTest(unittest.TestCase):
    def test_sctp_flag_is_lowercase_for_boolean_string_and_default_values(self):
        template = (TEMPLATES / "run_cnf_tests_sno.j2").read_text(encoding="utf-8")
        flag_line = next(
            line for line in template.splitlines()
            if "SCTPTEST_HAS_NON_CNF_WORKERS=" in line
        )
        expression = flag_line.split("SCTPTEST_HAS_NON_CNF_WORKERS=", 1)[1]
        for supplied, expected in (
            ({}, '"false"'),
            ({"sctp_host_non_cnf_workers": False}, '"false"'),
            ({"sctp_host_non_cnf_workers": True}, '"true"'),
            ({"sctp_host_non_cnf_workers": "false"}, '"false"'),
        ):
            with self.subTest(supplied=supplied):
                rendered = Environment().from_string(expression).render(**supplied)
                self.assertEqual(rendered.strip().rstrip("\\").strip(), expected)


if __name__ == "__main__":
    unittest.main()
