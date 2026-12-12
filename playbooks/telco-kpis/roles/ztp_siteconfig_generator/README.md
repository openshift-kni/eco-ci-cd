# ztp_siteconfig_generator

Render concrete ZTP site configs from a shared template branch (the
`ztp-site-configs-templates` branch of the site config templates repository,
directory `configs/ztp-site-configs/templates/`) and publish them as a new
branch.

## Inputs (extra vars)

| Var | Description |
|---|---|
| `ocp_version` | `4.22`, `5.0` or `5.1` |
| `spoke_profiles` | list of `{spoke, profile}` (`profile` = baseline/powersave/stdkernel for x86 bare metal, vm-x86 for KVM VMs, arm64 for aarch64) |
| `spoke_vaults` | `{spoke: {master0, masters, nodes}}` — already fetched from Vault by the Jenkins job |
| `ssh_public_key` | node SSH public key; read once from `ansible/ansible_group_all` (a spoke's own `masters.ssh_public_key` wins if present) |
| `spoke_dns` | `{spoke: "<hub bastion IP used as DNS>"}` — `HUB_CLUSTER`'s bastion if selected, else the spoke's default hub |
| `template_repo_url`, `template_repo_branch`, `template_repo_path` | template location |
| `target_repo_url`, `target_git_branch`, `target_repo_path` | where to push; each spoke is written under `<target_repo_path>/<ocp_version>/<spoke>/<profile>/` (default `kpi/ztp-site-configs`) |
| `git_repo_token` | GitLab token; not needed when both URLs are `file://`/local |
| `git_ssl_verify` | verify the GitLab TLS certificate (default false: the image lacks the corporate CA) |
| `dry_run` | render + validate + archive a preview, never push |
| `overwrite_branch` | allow replacing an existing target branch |
| `artifact_dir` | preview location (default `/artifacts`) |

The Vault mount only stores flat values, so `master0` carries
`sriov_nics_<role>` keys and a CSV `disabled_nics`; the role normalizes
them into `sriov_nics` / list form before validation and rendering
(nested maps/lists are still accepted, e.g. for direct runs).

## Behaviour

1. Validate the selections and Vault data (required keys, one profile per
   spoke, `<iface>_mac` for every used interface, and profile/platform
   consistency: vm-x86 needs a VM, arm64 needs aarch64 + the Ironic-agent
   override, the bare-metal profiles need a non-VM x86 model).
2. Clone the template branch and render one self-contained tree per spoke.
3. For each spoke, copy the requested `version_X.Y` trees and render its
   ClusterInstance, PolicyGenerator and top-level/version-level kustomizations.
   Vault holds the OCP >= 5.0 (`np`-suffixed) NIC names; for older versions the
   role sets `nic_names_np=false` (strip `npN`) unless the spoke sets
   `nic_names_preserve` or `nic_name_overrides`.
4. Validate each spoke tree (YAML, labels, kustomization/source-crs references,
   no `.j2` leftover) and write `<version>/<spoke>/<profile>/generation-metadata.yaml`
   plus a top-level summary.
5. Push a new orphan branch, or archive `ztp-siteconfig-preview/` on dry-run.

Output layout (`<target_repo_path>` defaults to `kpi/ztp-site-configs`):

```
<target_repo_path>/<ocp_version>/<spoke>/<profile>/
├── acmpolicygenerator/version_<X.Y>/...
├── clusterinstance/version_<X.Y>/...
└── generation-metadata.yaml
<target_repo_path>/generation-metadata.yaml   (summary)
```

A run may mix spokes, profiles and architectures; the PTP interface and
extra-manifest list are rendered per spoke.

## Testing

```bash
make test        # eco-ci-cd container (offline fixtures)
make test-local  # local ansible-playbook
```

Molecule (`molecule/default/`) builds throw-away local git repositories under
`/tmp/molecule-ztp-siteconfig`, so no network or Vault access is needed.
