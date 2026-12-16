"""Regression tests for SNO CNF scheduling labels and SCTP targeting."""

# Assisted-by: GPT-6 Luna OpenAI

import unittest
from pathlib import Path

import yaml


PLAYBOOK = (
    Path(__file__).resolve().parents[1]
    / "playbooks/cnf/configure-cnf-tests-sno.yaml"
)
SCTP_TEMPLATE = (
    Path(__file__).resolve().parents[1]
    / "playbooks/cnf/templates/sctp_load_mc.j2"
)


class ConfigureCnfTestsSnoSelectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))[0]
        cls.task_names = [task["name"] for task in play["tasks"]]
        cls.tasks = {task["name"]: task for task in play["tasks"]}

    def test_workercnf_scheduling_label_does_not_create_a_custom_pool(self):
        node_label = self.tasks[
            "Add the reference SNO CNF role to the single worker-capable node"
        ]["kubernetes.core.k8s"]["definition"]["metadata"]["labels"]

        self.assertEqual(node_label, {"node-role.kubernetes.io/workercnf": ""})
        self.assertNotIn(
            "Create the one-node workercnf MachineConfigPool", self.task_names
        )

    def test_sctp_machineconfig_targets_master_pool_for_the_sno(self):
        play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))[0]
        template = yaml.safe_load(SCTP_TEMPLATE.read_text(encoding="utf-8"))

        self.assertEqual(play["vars"]["cnf_nodes_role"], "workercnf")
        self.assertEqual(play["vars"]["sctp_machine_config_role"], "master")
        self.assertEqual(
            template["metadata"]["labels"]["machineconfiguration.openshift.io/role"],
            "{{ sctp_machine_config_role | default(cnf_nodes_role) }}",
        )
        self.assertIn("Wait for the master MCP SCTP rollout to finish", self.tasks)

    def test_playbook_rejects_partial_custom_pool_or_sctp_state(self):
        baseline = self.tasks[
            "Require a healthy baseline and no partial prior CNF setup"
        ]["ansible.builtin.assert"]["that"]

        self.assertIn("existing_workercnf_pool.resources | length == 0", baseline)
        self.assertIn("existing_sctp_machine_config.resources | length == 0", baseline)
        self.assertIn(
            "'node-role.kubernetes.io/workercnf' not in "
            "sno_nodes.resources[0].metadata.labels",
            baseline,
        )

    def test_playbook_rejects_an_unsupported_cnf_pool_role(self):
        role_check = self.tasks["Require the reference SNO CNF role"]
        checks = role_check["ansible.builtin.assert"]["that"]

        self.assertIn("cnf_nodes_role == 'workercnf'", checks)
        self.assertIn("sctp_machine_config_role == 'master'", checks)
        guard_index = self.task_names.index("Require the reference SNO CNF role")
        for mutation in (
            "Add the reference SNO CNF role to the single worker-capable node",
            "Enable SCTP on the SNO master pool",
        ):
            with self.subTest(mutation=mutation):
                self.assertLess(guard_index, self.task_names.index(mutation))


if __name__ == "__main__":
    unittest.main()
