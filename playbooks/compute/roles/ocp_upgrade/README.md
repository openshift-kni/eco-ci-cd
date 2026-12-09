# OCP upgrade

Upgrade the current cluster to one OCP release. A **hop** means one such upgrade step; repeat the role for a multi-step upgrade. The role does not plan the full upgrade path.

## Required settings

Set these for every upgrade:

```yaml
kubeconfig: /path/to/kubeconfig   # on the bastion
ocp_hop_target: "4.21"           # target major.minor
ocp_upgrade_channel: stable-4.21 # required for all modes; used to query the graph
```

## Choose a release

Choose one option:

1. **Cincinnati graph (default):** Set only the required settings. The role selects the highest target z-stream with an edge from the current release on `ocp_upgrade_channel`. It fails if no edge is found. When the graph provides a digest, the role checks the selected tag against it without pinning the upgrade command. Conditional edges may still be rejected by the cluster.
2. **Latest accepted stable:** Set `ocp_hop_use_latest_stable: true`. This selects the latest accepted final or RC release from the stable stream for `ocp_hop_target`; it does not check for a graph edge. For the same version, the final release takes priority over an RC.
3. **Specific release image:** Set `ocp_hop_image: <release-image>`. The role validates the image and uses the supplied reference for the upgrade. If registry authentication is required, set `ocp_upgrade_pull_secret` to the pull secret JSON.

Do not set `ocp_hop_image` together with `ocp_hop_use_latest_stable`. Automatic graph and stable-stream selection targets amd64.

For an EUS/canary installation, `python3 scripts/resolve-cincinnati-edge.py eus-install --from 4.20 --to 4.22` selects a graph-compatible source image. The script is under this role's `scripts/` directory.

### OCP 4.20 to 4.21 Sigstore acknowledgement

For a 4.20 to 4.21 hop, the role sets `ack-4.20-sigstore-in-4.21` and waits for the Upgradeable condition to clear, following cnf-pipeline2. If its `fbc-images-resolvable-integration-test-idms` NROP mirror exists, the role saves and temporarily removes it, then restores its original definition after the hop or a handled failure. Other mirrors are not removed. The acknowledgement does not verify release signatures; ensure any OCP release-image mirrors contain the required signatures. `ocp_upgrade_force` can still bypass release-verification safeguards.

## Optional settings

- `ocp_hop_then`: In graph mode, select an upgrade that also has a graph edge to this next major.minor, for example `"4.22"`. This does not perform the next upgrade.
- NROP `minor-long` and `range` select Accepted stable (including RC), EC, then nightly targets in preflight and retain each selection for its hop; their starting release check remains stable-only.
- `ocp_hop_allow_not_recommended: true`: Pass `--allow-not-recommended` to `oc adm upgrade`.
- `ocp_upgrade_force: true`: Pass `--allow-upgrade-with-warnings --force`. Both override options default to `false`; use them only when the risks are understood.
- `artifacts_folder`: Existing directory on the bastion for the upgrade summary; defaults to `/artifacts`.

## Run

Save the required settings and chosen options in `upgrade-vars.yml`, then run from the repository root with an inventory containing `bastion`:

```shell
ansible-playbook -i inventory playbooks/compute/ocp-upgrade.yml -e @upgrade-vars.yml
```

The role waits for completion and writes a summary such as `ocp-upgrade-hop-4-21.json` in `artifacts_folder`. The release image field contains a tag when available and is empty for digest-only references.

Multi-hop callers can first include `initialize_ocp_summary.yml` from this role,
then pass `ocp_upgrade_summary_initial_version: "{{ ocp_upgrade_summary_start_version }}"`
to each hop. The role updates `ocp-upgrades.yaml` after every completed hop;
the per-hop JSON files are still written.
