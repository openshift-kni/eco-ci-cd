# KubeVirt Agent-Based OpenShift workflow

This workflow configures the existing KNI-QE-53 hosting cluster and creates
the `vcp01` target cluster on KubeVirt VMs. It follows the repository's
`playbooks/` and `inventories/` layout.

See the [eco-ci-cd workflow guide](../../docs/ocp-agent-kubevirt-workflow.md)
for the component flow and end-to-end trigger commands.

The operational plays connect over SSH to the KNI-QE-53 bastion as `telcov10n`.
The site inventory is `inventories/ocp-agent/hosts.yml`; set
`SSH_PRIVATE_KEY_FILE` for the bastion connection or override
`ansible_ssh_private_key_file` at runtime.

The site profile is `inventories/ocp-agent/profiles/kni-qe-53.yml`. It contains
the IT-assigned static IP/MAC values, external DNS resolvers, VLAN 416,
StorageClass names, and bastion HTTP endpoint. DNS records are IT-managed and
are checked by the install workflow, never modified.

## Credential inputs

Provide these in the runner environment or as protected Ansible variables:

| Variable | Purpose |
|---|---|
| `HOST_KUBECONFIG` (or `KUBECONFIG`) | Runner-side hosting kubeconfig, staged on bastion with mode `0600` |
| `OCP_PULL_SECRET_PATH` | Runner-side pull secret, staged on bastion with mode `0600` |
| `OCP_SSH_PUBLIC_KEY_FILE` | Plain SSH public key injected into target nodes |
| `SSH_PRIVATE_KEY_FILE` | SSH key for the bastion and optional NFS maintenance |
| `KUBEVIRT_REDFISH_PASSWORD` | Redfish API/deployment password |

Never commit kubeconfigs, pull secrets, private keys, or Redfish credentials.

## Workflow

- `deploy-hosting-prerequisites.yml` reconciles LVMS, CNV, NMState/localnet,
  NFS provisioner/StorageClass, and kubevirt-redfish by importing the
  component task files under `playbooks/ocp-agent/tasks/`. NFS host/export
  setup lives in the separate `configure-nfs-server.yml` playbook.
- `upgrade-cnv-release-track.yml` explicitly switches the existing CNV
  Subscription between production and the OCP-matched nightly channel. It
  defaults to manual InstallPlan approval.
- `deploy-target-cluster.yml` creates the Agent-Based target cluster, publishes
  the ISO to the bastion HTTP service, verifies cluster-side HTTP access, and
  inserts it through Redfish. It imports the installation and smoke-check
  playbooks. Failure diagnostics are isolated in
  `tasks/collect-install-failure-diagnostics.yml`; cleanup is in
  `cleanup-target-cluster.yml`.

Production CNV is the default for fresh setup. Nightly mode uses the CNV minor
mapped from the hosting OCP minor. Redfish image resolution uses the installed
matching CNV CSV's `relatedImages` where possible; pass
`-e kubevirt_redfish_image=<immutable-image-digest>` if that metadata omits the
component. BundleDetails links are discovery references, not playbook inputs.

The NFS server/export address is intentionally not guessed. For fresh NFS
provisioning, set `nfs_server_address` and `nfs_server_export_path` to the
confirmed server/export. Existing cluster resources can be adopted with
`hosting_prerequisite_mode=adopt-existing`.

## Run sequence

Install the playbook's Ansible collections into this checkout before running
it. The repository's root requirements remain unchanged:

```bash
ansible-galaxy collection install -r playbooks/ocp-agent/requirements.yml -p ./collections
```

Set the secret and connection inputs in the execution environment:

```bash
export HOST_KUBECONFIG="$HOME/.kube/kni-qe-53"
export OCP_PULL_SECRET_PATH="$HOME/secrets/pull-secret.json"
export OCP_SSH_PUBLIC_KEY_FILE="$HOME/.ssh/id_ed25519.pub"
export SSH_PRIVATE_KEY_FILE="$HOME/.ssh/id_rsa"
export KUBEVIRT_REDFISH_PASSWORD='value-from-secret-store'
```

The target deployment stops in preflight if the pull secret is missing, before
it creates VMs or installer configuration files.

Generated files stay on bastion under `/home/telcov10n/project/ocp-agent` by
default. Override the root with `OCP_AGENT_REMOTE_ROOT` or
`-e ocp_agent_remote_root=/path`. Installer binaries, ISO, target kubeconfig,
and logs are stored under that root's `dist/` directory.

Adopt the already-configured hosting cluster and reconcile its prerequisites:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/deploy-hosting-prerequisites.yml
```

The default `hosting_prerequisite_mode=adopt-existing` verifies existing LVMS,
CNV, NMState, NFS, and Redfish resources. For a fresh hosting cluster, explicitly
use `-e hosting_prerequisite_mode=install-missing`; fresh LVMS creation also
requires reviewed device paths and `-e lvms_allow_device_initialization=true`.
The NFS server/export values must be supplied before a new NFS StorageClass is
created.

For CNV nightlies on a fresh hosting cluster, select both the setup mode and
nightly track:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/deploy-hosting-prerequisites.yml \
  -e hosting_prerequisite_mode=install-missing \
  -e cnv_catalog_mode=nightly
```

For an existing hosting cluster, change its CNV release track only through the
explicit upgrade workflow:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/upgrade-cnv-release-track.yml \
  -e cnv_upgrade_target_mode=nightly
```

Review the pending InstallPlan, then rerun with
`-e cnv_upgrade_approve_installplan=true` to let the playbook approve it.
After the CNV upgrade completes, rerun the hosting prerequisite workflow to
reconcile kubevirt-redfish to the image in the newly installed CNV CSV, with
the same release track selected explicitly, for example
`-e cnv_catalog_mode=nightly` after a nightly upgrade.

Create the target cluster and monitor installation:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/deploy-target-cluster.yml --tags install
```

The playbook verifies the IT-managed DNS records, static IP/MAC profile,
bastion SSH connection, and ISO HTTP reachability from a pod on the hosting
cluster before invoking Redfish. If the SSH key is not supplied through
`SSH_PRIVATE_KEY_FILE`, pass it explicitly with
`-e ansible_ssh_private_key_file=/path/to/private-key`. Bastion needs
`nmstatectl` (`nmstate` package) for static-network validation during Agent
ISO generation; the playbook installs the Kubernetes Python client libraries
there before running cluster modules.

When intentionally removing this target cluster's VMs and artifacts, run the
separate cleanup playbook:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/cleanup-target-cluster.yml --tags cleanup
```

Keep generated kubeconfig and password files in the protected remote `dist/`
directory on bastion; never print or commit them. Staged hosting kubeconfig and
pull secret files are under the remote `secrets/` directory with owner-only
permissions.
