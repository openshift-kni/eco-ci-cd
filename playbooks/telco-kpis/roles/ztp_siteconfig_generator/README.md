# ztp_siteconfig_generator

Render concrete ZTP site configs from a shared template branch (the
`ztp-site-configs-templates` branch of the site config templates repository,
directory `configs/ztp-site-configs/templates/`) and publish them as a new
branch.

## Inputs (extra vars)

| Var | Description |
|---|---|
| `ocp_version` | `4.22`, `5.0` or `5.1` |
| `spoke_profiles` | list of `{spoke, profile}` (`profile` = baseline/powersave/stdkernel) |
| `spoke_vaults` | `{spoke: {master0, masters, nodes}}` — already fetched from Vault by the Jenkins job |
| `ssh_public_key` | node SSH public key; read once from `ansible/ansible_group_all` (a spoke's own `masters.ssh_public_key` wins if present) |
| `spoke_dns` | `{spoke: "<hub bastion IP used as DNS>"}` — `HUB_CLUSTER`'s bastion if selected, else the spoke's default hub |
| `template_repo_url`, `template_repo_branch`, `template_repo_path` | template location |
| `target_repo_url`, `target_git_branch` | where to push |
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
   spoke, `<iface>_mac` for every used interface, same `arch` across the run).
2. Clone the template branch, copy the requested `version_X.Y` tree.
3. Render the per-spoke ClusterInstance and PolicyGenerator, plus the top-level
   and version-level kustomizations. Vault holds the OCP >= 5.0 (`np`-suffixed)
   NIC names; for older versions the role sets `nic_names_np=false` (strip
   `npN`) unless the spoke sets `nic_names_preserve` or `nic_name_overrides`.
4. Validate the output (YAML, labels, kustomization/source-crs references, no
   `.j2` leftover) and write `generation-metadata.yaml`.
5. Push a new orphan branch, or archive `ztp-siteconfig-preview/` on dry-run.

The PTP interface is rendered into the per-spoke policy, so a run may mix
spokes whose PTP NIC names differ. The profile files are shared, so `arch`
must be the same across the run.

## Testing

```bash
make test        # eco-ci-cd container (offline fixtures)
make test-local  # local ansible-playbook
```

Molecule (`molecule/default/`) builds throw-away local git repositories under
`/tmp/molecule-ztp-siteconfig`, so no network or Vault access is needed.
