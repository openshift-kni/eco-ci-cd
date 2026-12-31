# KubeVirt Agent Cluster Workflow in eco-ci-cd

This guide describes how the KNI-QE-53 KubeVirt Agent workflow is organized in
eco-ci-cd and how to run it from the repository root. It operates an existing
KNI-QE-53 hosting cluster and creates the `vcp01` compact target cluster as
three KubeVirt control-plane VMs.

## Where the workflow lives

```text
inventories/ocp-agent/
  hosts.yml                         Bastion SSH target and local delegation host
  profiles/kni-qe-53.yml            Site IPs, MACs, DNS, storage, and endpoints

playbooks/ocp-agent/
  deploy-hosting-prerequisites.yml  Hosting-cluster entry point
  configure-nfs-server.yml          Optional NFS host/export setup
  reconcile-hosting-cluster.yml     Imports hosting component tasks
  tasks/
    lvms.yml                        LVMS operator, LVMCluster, VM StorageClass
    cnv.yml                         CNV subscription and HyperConverged readiness
    physnet.yml                     NMState, localnet, bridge mapping, NAD
    nfs-storage.yml                 NFS provisioner and redfish-nfs StorageClass
    redfish.yml                     kubevirt-redfish deployment and image choice
    collect-install-failure-diagnostics.yml
  upgrade-cnv-release-track.yml     Explicit production/nightly CNV switch
  deploy-target-cluster.yml         Target install and verification entry point
  install-agent-cluster.yml         VM, Agent ISO, Redfish boot, install waits
  verify-target-cluster.yml         Target API, nodes, and operator checks
  cleanup-target-cluster.yml        Explicit target VM and artifact cleanup
```

The entry points use eco-ci-cd's `ansible.cfg` and collection path. Install the
workflow's collections from the repository root:

```bash
ansible-galaxy collection install \
  -r playbooks/ocp-agent/requirements.yml -p ./collections
```

All Ansible commands below assume the current directory is the eco-ci-cd root.

## What happens end to end

```mermaid
flowchart TD
  Runner[eco-ci-cd Ansible runner]
  Profile[KNI-QE-53 site profile]
  Host[Existing KNI-QE-53 hosting cluster]
  LVMS[LVMS / lvms-vg1]
  CNV[CNV / KubeVirt]
  Net[physnet NAD on existing br-ex]
  NFS[NFS provisioner / redfish-nfs]
  Redfish[kubevirt-redfish API]
  Bastion[Bastion execution host and HTTP store :8081]
  VMs[Three target control-plane VMs]
  Target[vcp01 target OpenShift]

  Runner --> Profile
  Runner -->|SSH / Ansible| Bastion
  Bastion --> Host
  Host --> LVMS
  Host --> CNV
  Host --> Net
  Host --> NFS
  Host --> Redfish
  Bastion -->|HTTP ISO URL| Redfish
  Redfish -->|CDI imports ISO| NFS
  LVMS -->|VM root disks| VMs
  Net -->|Static IP and assigned MAC| VMs
  NFS -->|Boot-media PVCs| VMs
  Redfish -->|Insert media and power control| VMs
  VMs --> Target
  Bastion -->|Wait and verify| Target
```

The hosting prerequisite entry point runs optional NFS host/export setup, then
reconciles LVMS, CNV, the `physnet` localnet, the NFS provisioner/StorageClass,
and kubevirt-redfish on bastion. The site profile defaults to `adopt-existing`,
which checks and reuses the KNI-QE-53 resources already installed. It does not
switch the CNV release track implicitly.

The target entry point checks IT-managed DNS and the static network profile,
creates three VMs with their assigned MAC addresses and static IPs, generates
the Agent-Based installer ISO on bastion, publishes it to
`/opt/http_store/data/agent.x86_64.iso`, then checks that a hosting-cluster
pod can fetch it from `http://10.6.159.141:8081/agent.x86_64.iso`. kubevirt-redfish
then inserts that URL as virtual media; CDI stores each boot image on
`redfish-nfs`, while the VM root disks use `lvms-vg1`. The installer boots the
VMs and forms the compact target cluster. The entry point then runs the
separate target smoke checks.

The profile maps the target nodes to `10.6.159.142`–`.144` and MAC addresses
`52:54:00:03:00:01`–`...:03`. API and ingress VIPs are `10.6.159.145` and
`10.6.159.148`; the machine network is `10.6.159.0/24` with gateway
`10.6.159.254` and resolvers `10.6.159.136`, `10.6.159.141`. DNS records are
IT-managed and only validated by the playbooks. The localnet policy maps
`physnet` to existing `br-ex`; the network uplink/switch path must already
carry VLAN 416. This automation does not add a VLAN tag.

## Configure runner credentials

Supply credentials on the Ansible runner at runtime. Do not store kubeconfigs,
pull secrets, SSH private keys, or Redfish passwords in the inventory or commits.
The playbooks stage the hosting kubeconfig and target pull secret on bastion in
the remote `secrets/` directory with mode `0600`.

```bash
export HOST_KUBECONFIG="$HOME/.kube/kni-qe-53"
export OCP_PULL_SECRET_PATH="$HOME/secrets/pull-secret.json"
export OCP_SSH_PUBLIC_KEY_FILE="$HOME/.ssh/id_ed25519.pub"
export SSH_PRIVATE_KEY_FILE="$HOME/.ssh/id_rsa"
export KUBEVIRT_REDFISH_PASSWORD='value-from-secret-store'
```

Bastion needs `nmstatectl` (the `nmstate` package) to validate the AgentConfig
static network. Ansible connects as `telcov10n` using the key configured by
`SSH_PRIVATE_KEY_FILE`; override it with
`-e ansible_ssh_private_key_file=/path/to/private-key` if needed. The remote
workspace defaults to `/home/telcov10n/project/ocp-agent`; override it with
`OCP_AGENT_REMOTE_ROOT` or `-e ocp_agent_remote_root=/path`.

## Trigger the whole process

### 1. Reconcile hosting prerequisites

For the existing KNI-QE-53 cluster, keep the profile's `adopt-existing` mode:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/deploy-hosting-prerequisites.yml
```

This checks the installed LVMS, CNV, localnet/NAD, `redfish-nfs`, and
kubevirt-redfish resources. If the profile does not match the installed CNV
track, use the explicit track workflow below before rerunning reconciliation.

For a new hosting cluster, `hosting_prerequisite_mode=install-missing` enables
operator and resource setup. LVMS creation requires explicit reviewed
`lvms_device_paths` and `lvms_allow_device_initialization=true`. To manage the
NFS server itself, provide the NFS host, address, export path, allowed client
CIDR, and SSH access, then enable `nfs_server_manage=true`. The current profile
leaves these NFS server values blank because the confirmed endpoint is not
recorded there; existing NFS resources are adopted by default.

### 2. Optionally switch CNV to its matching nightly track

The nightly catalog version is selected from the hosting OCP minor in the site
profile. On the existing cluster, change release tracks only with this
playbook:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/upgrade-cnv-release-track.yml \
  -e cnv_upgrade_target_mode=nightly
```

The playbook defaults to manual InstallPlan approval and reports the pending
plan. Review it, then rerun with
`-e cnv_upgrade_approve_installplan=true`. Wait for the target CSV and
HyperConverged `Available=True`, then reconcile Redfish to the installed CNV
bundle image:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/deploy-hosting-prerequisites.yml \
  -e cnv_catalog_mode=nightly
```

For a new hosting cluster, select `hosting_prerequisite_mode=install-missing`
and `cnv_catalog_mode=nightly` in the prerequisite command instead. CNV
production catalogs are the default. kubevirt-redfish is deployed separately;
its digest-pinned image is resolved from the installed CNV CSV's
`relatedImages`, so the playbooks do not need CNV Version Explorer URLs.

### 3. Install and verify the target cluster

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/deploy-target-cluster.yml --tags install
```

The target playbook verifies the pull secret before creating VMs or installer
configuration. It validates DNS from bastion, uses the static IP/MAC pairs,
uploads the generated ISO, checks HTTP access from a pod on the hosting
cluster, inserts virtual media through Redfish, waits for bootstrap/install,
and runs target-cluster smoke checks. Bootstrap or install failures print
installer output, target VM/storage/events state, and recent kubevirt-redfish
logs. Installer artifacts and the target kubeconfig are under the remote
`dist/` directory on bastion.

### 4. Clean up only when intended

Cleanup is a separate command and removes the target VMs and related artifacts:

```bash
ansible-playbook -i inventories/ocp-agent/hosts.yml \
  playbooks/ocp-agent/cleanup-target-cluster.yml --tags cleanup
```

Review the site profile before running a new cluster name or network. Do not
reuse the KNI-QE-53 addresses, MACs, or VIPs for another target cluster without
new IT reservations.
