"""Ensure job-supplied CNF options remain data when shell exports are sourced."""

import re
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from jinja2 import Environment
import yaml


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "playbooks/cnf/templates/run_cnf_tests_sno.j2"
MNO_TEMPLATE = ROOT / "playbooks/cnf/templates/run_cnf_tests.j2"
PLAYBOOK = ROOT / "playbooks/cnf/deploy-run-cnf-tests-script.yaml"
SNO_WRAPPER = ROOT / "scripts/cnf/run-cnf-tests-sno.sh"


class CnfRunnerShellQuotingTest(unittest.TestCase):
    def test_preparer_selects_sno_template_only_for_opt_in_execution(self):
        tasks = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))[0]["tasks"]
        makefile = next(task for task in tasks if task["name"] == "Run CNF tests via makefile. OCP >= 4.15")
        prepare = next(task for task in makefile["block"] if task["name"] == "Prepare execute shell script")
        source = prepare["ansible.builtin.template"]["src"]
        self.assertIn("cnf_execute_tests_in_playbook | bool and cnf_isolate_multinetworkpolicy | bool", source)
        self.assertIn("run_cnf_tests_sno.j2", source)
        self.assertIn("run_cnf_tests.j2", source)

    def test_mno_template_keeps_its_original_filter(self):
        template = MNO_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn('SRIOV_NODE_AND_DEVICE_NAME_FILTER="{{ cnf_worker_name }}:', template)
        self.assertNotIn("cnf_execute_tests_in_playbook", template)

    def test_template_preserves_supplied_skip_filter(self):
        environment = Environment()
        environment.filters["quote"] = shlex.quote
        environment.filters["bool"] = bool
        environment.filters["regex_escape"] = re.escape
        template = environment.from_string(TEMPLATE.read_text(encoding="utf-8"))
        for sno, original in ((True, ""), (True, "[[]sctp[]]"), (False, "[[]sctp[]]")):
            with self.subTest(sno=sno, original=original):
                rendered = template.render(
                    kubeconfig="/tmp/kubeconfig",
                    ansible_env={"HOME": "/tmp"},
                    container_registry="registry.example.com/openshift4",
                    cnf_tests_rhel="9",
                    dpdk_tests_rhel="9",
                    containers_version="4.20",
                    features="sctp|dpdk",
                    role_worker_cnf="workercnf",
                    cnf_test_dir="/tmp/cnf-run",
                    cnf_sno_node_name="master0",
                    cnf_interfaces="ens7f0np0,ens7f3np3",
                    cnf_tests_skip=original,
                    cnf_execute_tests_in_playbook=sno,
                    cnf_isolate_multinetworkpolicy=sno,
                )
                exports = "\n".join(line for line in rendered.splitlines() if line.startswith("export "))
                self.assertIn('SRIOV_NODE_AND_DEVICE_NAME_FILTER="^master0:(ens7f0np0|ens7f3np3)$"', exports)
                if original:
                    result = subprocess.run(
                        ["bash", "-c", 'set -eu; source /dev/stdin; printf "%s" "$SKIP_TESTS"'],
                        input=exports,
                        text=True,
                        capture_output=True,
                        check=True,
                    )
                    self.assertEqual(result.stdout, original)
                else:
                    self.assertNotIn("export SKIP_TESTS=", exports)

    def test_sno_wrapper_adds_dpdk_skip_to_caller_filter(self):
        wrapper = SNO_WRAPPER.read_text(encoding="utf-8")
        assignment = next(line for line in wrapper.splitlines() if line.startswith('readonly CNF_SNO_TESTS_SKIP='))
        self.assertIn('ANSIBLE_CNF_TESTS_SKIP="$CNF_SNO_TESTS_SKIP"', wrapper)
        for original, expected in (("", "[[]dpdk[]]"), ("[[]sctp[]]", "[[]sctp[]]|[[]dpdk[]]")):
            with self.subTest(original=original):
                result = subprocess.run(
                    ["bash", "-c", f'{assignment}\nprintf "%s" "$CNF_SNO_TESTS_SKIP"'],
                    env={"CNF_TESTS_SKIP": original},
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(result.stdout, expected)

    def test_sno_wrapper_rejects_dpdk_only_features(self):
        wrapper = SNO_WRAPPER.read_text(encoding="utf-8")
        fail = wrapper[wrapper.index("fail() {"):].split("\n}", 1)[0] + "\n}"
        validate = wrapper[wrapper.index("validate_features() {"):].split("\n}", 1)[0] + "\n}"
        for features, accepted in (("dpdk", False), ("sctp|dpdk", True)):
            with self.subTest(features=features):
                result = subprocess.run(
                    ["bash", "-c", f"{fail}\n{validate}\nvalidate_features"],
                    env={"CNF_SNO_FEATURES": features},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode == 0, accepted, result.stderr)

    def test_sno_wrapper_defaults_to_pinned_native_source(self):
        wrapper = SNO_WRAPPER.read_text(encoding="utf-8")
        assignments = "\n".join(
            line for line in wrapper.splitlines()
            if line.startswith((
                "readonly DEFAULT_RUN_ROOT=", "readonly CNF_TEST_RUN_ROOT=",
                "readonly CNF_SNO_SOURCE_REF=", "readonly CNF_SNO_SOURCE_REPO=",
            ))
        )
        pinned_ref = "67c49231f2f91f65a02442c4dd583b514ccad89b"
        for overrides, expected_ref, expected_repo in (
            ({}, pinned_ref, f"/home/telcov10n/project/sno-cnf-tests-manual/native-sno-{pinned_ref}.git"),
            ({"CNF_TEST_RUN_ROOT": "/tmp/opencode/sno-run"},
             pinned_ref, f"/tmp/opencode/sno-run/native-sno-{pinned_ref}.git"),
            ({"CNF_SNO_SOURCE_REF": "a" * 40, "CNF_SNO_SOURCE_REPO": "/tmp/opencode/custom.git"},
             "a" * 40, "/tmp/opencode/custom.git"),
        ):
            with self.subTest(overrides=overrides):
                result = subprocess.run(
                    ["bash", "-c", f'{assignments}\nprintf "%s\\n%s" "$CNF_SNO_SOURCE_REF" "$CNF_SNO_SOURCE_REPO"'],
                    env={"HOME": "/home/telcov10n", **overrides},
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(result.stdout.splitlines(), [expected_ref, expected_repo])

    def test_job_parameters_cannot_execute_when_exports_are_sourced(self):
        environment = Environment()
        environment.filters["quote"] = shlex.quote
        environment.filters["regex_escape"] = re.escape
        environment.filters["bool"] = bool
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "unexpected-command"
            payload = f"$(touch {marker}) ' \" `touch {marker}`"
            rendered = environment.from_string(TEMPLATE.read_text(encoding="utf-8")).render(
                kubeconfig="/tmp/kubeconfig",
                ansible_env={"HOME": "/tmp"},
                container_registry="registry.example.com/openshift4",
                cnf_tests_rhel="9",
                dpdk_tests_rhel="9",
                containers_version="4.20",
                ginkgo_additional_params=payload,
                cnf_tests_skip=payload,
                features="sctp|multinetworkpolicy",
                role_worker_cnf="workercnf",
                cnf_test_dir="/tmp/cnf-run",
                cnf_sno_node_name="master0",
                cnf_interfaces="ens7f0np0,ens7f3np3",
            )
            exports = "\n".join(line for line in rendered.splitlines() if line.startswith("export "))
            result = subprocess.run(
                ["bash", "-c", 'set -eu; source /dev/stdin; printf "%s\\n%s\\n" "$GINKGO_PARAMS" "$SKIP_TESTS"'],
                input=exports,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(result.stdout.splitlines(), [f"--timeout=24h -v {payload}", payload])
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
