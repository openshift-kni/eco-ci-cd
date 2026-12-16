"""Regression tests for the SNO CNF MachineConfigPool selector."""

# Assisted-by: GPT-6 Luna OpenAI

import unittest
from pathlib import Path

import yaml


PLAYBOOK = (
    Path(__file__).resolve().parents[1]
    / "playbooks/cnf/configure-cnf-tests-sno.yaml"
)


class ConfigureCnfTestsSnoSelectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))[0]
        cls.task_names = [task["name"] for task in play["tasks"]]
        cls.tasks = {task["name"]: task for task in play["tasks"]}

    def test_workercnf_pool_selector_matches_the_node_label(self):
        node_label = self.tasks[
            "Add the reference SNO CNF role to the single worker-capable node"
        ]["kubernetes.core.k8s"]["definition"]["metadata"]["labels"]
        pool_selector = self.tasks[
            "Create the one-node workercnf MachineConfigPool"
        ]["kubernetes.core.k8s"]["definition"]["spec"]["nodeSelector"][
            "matchLabels"
        ]

        self.assertEqual(node_label, {"node-role.kubernetes.io/workercnf": ""})
        self.assertEqual(pool_selector, node_label)

    def test_playbook_rejects_an_unsupported_cnf_pool_role(self):
        role_check = self.tasks["Require the reference SNO CNF role"]
        checks = role_check["ansible.builtin.assert"]["that"]

        self.assertIn("cnf_nodes_role == 'workercnf'", checks)
        guard_index = self.task_names.index("Require the reference SNO CNF role")
        for mutation in (
            "Add the reference SNO CNF role to the single worker-capable node",
            "Create the one-node workercnf MachineConfigPool",
        ):
            with self.subTest(mutation=mutation):
                self.assertLess(guard_index, self.task_names.index(mutation))


if __name__ == "__main__":
    unittest.main()
