# ztp_siteconfig_generator

Render concrete ZTP site configs from a shared template branch (the
`ztp-site-configs-templates` branch of the site config templates repository,
directory `configs/ztp-site-configs/templates/`) and publish them as a new
branch.

## Inputs (extra vars)

| Var | Description |
|---|---|
| `ocp_version` | `4.22`, `5.0`, `5.1` or `5.2` |
| `spoke_profiles` | list of `{spoke, profile}` (`profile` = baseline/powersave/stdkernel for x86 bare metal, vm-x86 for KVM VMs, arm64 for aarch64) |
| `spoke_vaults` | `{spoke: {master0, masters, nodes}}` — already fetched from Vault by the Jenkins job |
| `ssh_public_key` | node SSH public key; read once from `ansible/ansible_group_all` (a spoke's own `masters.ssh_public_key` wins if present) |
| `spoke_dns` | `{spoke: "<hub bastion IP used as DNS>"}` — `HUB_CLUSTER`'s bastion if selected, else the spoke's default hub |
| `template_repo_url`, `template_repo_branch`, `template_repo_path` | template location |
| `target_repo_url`, `target_git_branch`, `target_repo_path` | where to push; each spoke is written under `<target_repo_path>/<ocp_version>/<spoke>/<profile>/` (default `ztp-site-configs`) |
| `git_repo_token` | GitLab token; not needed when both URLs are `file://`/local |
| `commit_output_file` | optional controller-side file that receives the pushed commit SHA |
| `spoke_hubs` | optional spoke→hub map recorded per selection in the generation metadata (`unknown` when absent); deploy-spoke-ztp.yml refuses a branch whose recorded hub differs from the deploying hub |
| `dry_run` | render + validate + archive a preview, never push |
| `disable_image_signature_validation` | `false` (default: keep sigstore verification, never include the MachineConfig), `auto` (each spoke's extra-manifests-cm carries the disable-image-sig-validation MachineConfig on OCP >= 5.0, keeping verification on older versions) or `true` (always include it). The MachineConfig sets the installed node's containers `policy.json` to `insecureAcceptAnything`, so nodes accept unsigned release/component images — the generation-side mitigation for arm64 spokes on `-multi` releases whose hub mirror lacks the per-arch entry signature. It does not affect the discovery-time `ignitionConfigOverride`. |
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
   The clone, the rendered tree and the push live on the play's target host
   (the bastion, so git verifies the internal GitLab certificate); the
   controller fetches the template trees once to render the Jinja sources and
   validates a copy of the output.
3. For each spoke, copy the requested `version_X.Y` trees and render its
   ClusterInstance, PolicyGenerator and top-level/version-level kustomizations.
   Vault holds the OCP >= 5.0 (`np`-suffixed) NIC names; for older versions the
   role sets `nic_names_np=false` (strip `npN`) unless the spoke sets
   `nic_names_preserve` or `nic_name_overrides`.
   The common policy's catalog sources render from
   `acmpolicygenerator/version_X.Y/catalog-defaults.yaml` (defaults merged
   with the spoke profile's overrides; entries without an image are not
   rendered — e.g. arm64 gets no `certified-operators-custom`). The data file
   and `ran-common.yaml.j2` are dropped from the output.
4. Validate each spoke tree (YAML, labels, kustomization/source-crs references,
   no `.j2` leftover) and write `<version>/<spoke>/<profile>/generation-metadata.yaml`
   plus a top-level summary.
5. Push a new orphan branch, or archive `ztp-siteconfig-preview/` on dry-run.

Output layout (`<target_repo_path>` defaults to `ztp-site-configs`):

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
