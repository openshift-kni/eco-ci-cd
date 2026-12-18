"""Ensure the opt-in SNO runner uses a pinned native suite, without source patches."""

import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
PLAYBOOK = ROOT / "playbooks/cnf/deploy-run-cnf-tests-script.yaml"
SCRIPT = ROOT / "scripts/cnf/run-cnf-tests-sno.sh"
SNO_TASKS = ROOT / "playbooks/cnf/tasks/run-cnf-tests-sno.yaml"


class CnfSnoNativeSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))[0]
        cls.tasks = play["tasks"]
        cls.script = SCRIPT.read_text(encoding="utf-8")

    def test_native_source_is_pinned_only_for_sno(self):
        revision_check = next(
            task for task in self.tasks
            if task["name"] == "Require the source-based test runner for SNO execution"
        )
        self.assertIn(
            "cnf_test_git_ref | default('') is match('^[0-9a-f]{40}$')",
            revision_check["ansible.builtin.assert"]["that"],
        )

        clone_block = next(task for task in self.tasks if task["name"] == "Run CNF tests via makefile. OCP >= 4.15")
        normal_clone = next(task for task in clone_block["block"] if task["name"] == "Clone cnf-feature-deploy project")
        sno_clone = next(task for task in clone_block["block"] if task["name"] == "Clone the pinned native SNO CNF test revision")
        self.assertIn("not", normal_clone["when"])
        self.assertEqual(sno_clone["ansible.builtin.git"]["version"], "{{ cnf_test_git_ref }}")
        self.assertNotIn("rescue", sno_clone)

    def test_runner_requires_a_bare_repo_and_does_not_patch_upstream_go(self):
        self.assertIn('CNF_SNO_SOURCE_REF must be the full commit SHA', self.script)
        self.assertIn('rev-parse --is-bare-repository', self.script)
        self.assertIn('cat-file -e "${CNF_SNO_SOURCE_REF}^{commit}"', self.script)
        self.assertIn('"cnf_test_git_ref": os.environ["CNF_PINNED_SOURCE_REF"]', self.script)
        self.assertNotIn("adapt_sno_dpdk", self.script)
        self.assertNotIn("prepare-cnf-tests-sno", PLAYBOOK.read_text(encoding="utf-8"))

    def test_sno_cluster_checks_share_one_condition_before_common_preparation(self):
        names = [task["name"] for task in self.tasks]
        block = self.tasks[names.index("Validate the opt-in SNO cluster before test preparation")]
        self.assertEqual(
            block["when"],
            "cnf_execute_tests_in_playbook | bool and cnf_isolate_multinetworkpolicy | bool",
        )
        self.assertEqual(
            [task["name"] for task in block["block"]],
            [
                "Read the opt-in SNO nodes before test preparation",
                "Read the built-in master pool before test preparation",
                "Require a healthy one-node master and worker SNO",
                "Save the validated SNO node name for the included execution tasks",
                "Inspect SR-IOV node state for the explicitly selected test interfaces",
                "Require selected SR-IOV PFs to exist and support VFs",
            ],
        )
        self.assertTrue(all("when" not in task for task in block["block"]))
        self.assertLess(
            names.index(block["name"]), names.index("Gather cluster network information")
        )

    def test_sriov_integration_waits_for_active_service_ca_leader(self):
        tasks = yaml.safe_load(SNO_TASKS.read_text(encoding="utf-8"))[0]["block"]
        names = [task["name"] for task in tasks]
        deployment = tasks[names.index("Wait for the service-ca deployment before running SR-IOV tests")]
        initial = tasks[names.index("Read the service-ca leader lease before checking renewal")]
        renewal = tasks[names.index("Wait for the service-ca leader to renew its lease")]
        self.assertLess(names.index(deployment["name"]), names.index(initial["name"]))
        self.assertLess(names.index(initial["name"]), names.index(renewal["name"]))
        self.assertLess(names.index(renewal["name"]),
                        names.index("Run all remaining original suites with MNP specs excluded"))
        self.assertEqual({task["when"] for task in (deployment, initial, renewal)},
                         {"'sriov' in features.split('|')"})
        self.assertIn("availableReplicas", deployment["until"])
        self.assertEqual(renewal["kubernetes.core.k8s_info"]["kind"], "Lease")
        self.assertIn("sno_service_ca_initial_lease.resources", renewal["until"])
        self.assertGreater(renewal["retries"] * renewal["delay"], 270)


if __name__ == "__main__":
    unittest.main()
