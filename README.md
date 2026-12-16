# eco-ci-cd



Comprehensive Ansible automation framework for Telco Verification CI/CD pipelines, providing end-to-end OpenShift cluster deployment, CNF testing, and infrastructure management capabilities.

## Overview

This repository contains a comprehensive collection of Ansible playbooks, roles, and automation tools designed to streamline Telco Verification CI/CD operations. The framework supports:

- **OpenShift Cluster Deployment**: Automated hybrid multinode OCP deployment with agent-based installation
- **Infrastructure Management**: Bare-metal hypervisor and VM bastion deployment automation
- **CNF Testing**: Cloud-Native Network Function testing and validation frameworks
- **Operator Management**: Automated OpenShift operator deployment and configuration

## Available Roles

### Core Infrastructure Roles

| Role Name | Purpose | Documentation |
|-----------|---------|---------------|
| `oc_client_install` | Installs and configures OpenShift CLI (oc) client | [Documentation](playbooks/roles/oc_client_install/) |
| `ocp_operator_deployment` | Manages OpenShift operator lifecycle and deployment | [Documentation](playbooks/roles/ocp_operator_deployment/) |
| `ocp_version_facts` | Retrieves and manages OpenShift version information | [Documentation](playbooks/roles/ocp_version_facts/) |
| `container_image_mirror` | Mirrors and manages container images between registries | [Documentation](playbooks/roles/container_image_mirror/) |

### Infrastructure Deployment Roles

| Role Name | Purpose | Documentation |
|-----------|---------|---------------|
| `kickstart_iso` | Creates custom kickstart ISO images for bare-metal deployment | [Documentation](playbooks/infra/roles/kickstart_iso/) |
| `registry_gui_deploy` | Deploys container registry with GUI interface | [Documentation](playbooks/infra/roles/registry_gui_deploy/) |

### Compute and Performance Roles

| Role Name | Purpose | Documentation |
|-----------|---------|---------------|
| `configurecluster` | Configures cluster-wide performance and compute settings | [Documentation](playbooks/compute/nto/roles/configurecluster/) |

## Utility Scripts

| Script | Purpose | Usage |
|--------|---------|--------|
| `clone-z-stream-issue.py` | Clone and manage z-stream issues | Issue management automation |
| `fail_if_any_test_failed.py` | Test result validation and failure reporting | CI/CD pipeline validation |
| `send-slack-notification-bot.py` | Send notifications to Slack channels | CI/CD notification system |

## Prerequisites

- **Ansible**: Version 2.9 or higher
- **Python**: Version 3.8 or higher
- **python3-passlib**: Version 1.7.4 or higher
- **python3-jmespath**: Version 0.9.4 or higher
- **SSH Access**: To hypervisor and bastion hosts


## Installation and Setup

### 1. Clone the Repository

```bash
git clone https://github.com/yourusername/eco-ci-cd.git
cd eco-ci-cd
```

### 2. Install Dependencies

```bash
# Install Ansible collection dependencies
ansible-galaxy collection install -r requirements.yml
```

## Polarion uploader

The standalone `playbooks/upload-polarion-report.yaml` playbook can prepare JUnit
reports and deliver them through the [Polarion REST API](https://developer.siemens.com/polarion/2512/rest-api-spec.html).
It does not invoke Data Router, Report Portal or Slack. The caller must supply a
REST-enabled server, a token with project and test record access, and a template
that starts with no records. Keep the lane's final JUnit verification enabled.
A delivery receipt confirms the records stored in Polarion. Test pass/fail and
the Polarion run's workflow status are separate.

### Choose one input mode

For **prepared reports**, set `polarion_reports_dir` to the directory of
Polarion XML on the bastion. The uploader reads every top-level `*.xml` file.
The uploader sends cases with a `polarion-testcase-id` property. The optional
`polarion-testcase-project-id` selects another testcase project, and
`polarion-parameter-*` properties identify parameterized executions. A failure
maps to `failed`, an error or skipped result maps to `blocked`, and a testcase
without those elements maps to `passed`. Malformed XML, duplicate cases with
the same parameters and inputs with no mapped cases fail before any HTTP
request. Input XML is never modified.

For **raw or mixed reports**, omit `polarion_reports_dir`. Supply
`polarion_junit_files` and `polarion_mapping_file`, plus `polarion_prepared_files`
when processed reports are available. The playbook copies the converter and
mapping into a private, temporary directory on the bastion. Conversion runs
without the Polarion token. The uploader receives only that run's converted
directory. Cleanup removes the temporary scripts, mapping and XML on success
and failure. The original reports and the controller mapping stay untouched.

For networking, use the processed downstream and eco-gotests reports once each.
Convert the raw NMD, CNF Features and MetalLB reports only. A caller that stages
the five files under one build-specific path can use the following variables.

```yaml
polarion_mapping_file: /path/to/cnf-polarion/conf/test_id_mapping.yaml
polarion_testcase_id_prefix: OCP-
polarion_prepared_files:
  - /path/to/build/report_polarion.xml
  - /path/to/build/report_testrun.xml
polarion_junit_files:
  - /path/to/build/junit_nmd_report.xml
  - /path/to/build/junit_test-result.xml
  - /path/to/build/junit-report.xml
```

Choose files from the current build and its corresponding phase 1 job.
Every input needs a distinct basename. The converter preserves explicit IDs,
uses numeric `test_id` labels with an explicit prefix, and otherwise checks
the supplied name mappings. JSON parameters distinguish iterations. Ambiguous
names stay unmapped. Failed suite setup or teardown and duplicate executions
stop preparation before the uploader starts. To inspect coverage without
contacting Polarion, run `python3 scripts/convert-junit-to-polarion.py --help` and follow the example without `--output-dir`.

### Delivery and coverage

After creating a run, the uploader reads back every mapped record and verifies
its identity, outcome, duration and parameters. Both verified states return
zero and write a compact delivery receipt.

| State | Meaning |
|-------|---------|
| `confirmed` | Every testcase was mapped and verified. |
| `incomplete` | All mapped records were verified. The playbook warns about missing IDs and the number of unmapped failures or errors. |

Incomplete runs keep `[INCOMPLETE: N unmapped]` in their title. The private
attempt file lists each unmapped case's source file, one-based index, name
and outcome. The receipt contains counts only for these cases. An unmapped
test failure must still fail final JUnit verification. Missing inputs, zero
mapped cases, HTTP failures and unconfirmed results remain fatal.
Never repeat an upload simply because coverage is incomplete.

Supply these variables through the caller or inventory, keeping the token in
the existing secret-management path rather than a command argument or tracked file:

| Variable | Purpose |
|----------|---------|
| `polarion_url` | HTTPS base URL ending in `/polarion`. |
| `polarion_token` | CI personal access token; upload task output is suppressed. |
| `polarion_project` | Target project, default `OSE`. |
| `polarion_template_id` | Actual template ID, not its display title. |
| `polarion_title` | Final run title, including the lane and OCP version. |
| `polarion_reports_dir` | Prepared-only mode. XML directory on the bastion. |
| `polarion_junit_files` | Conversion mode. Nonempty list of absolute raw JUnit paths on the bastion. |
| `polarion_prepared_files` | Optional list of absolute prepared XML paths to include during conversion. |
| `polarion_mapping_file` | Controller-side YAML mapping in the cnf-polarion format. Required for conversion. |
| `polarion_receipt_file` | Bastion delivery receipt. Use the same path for the same attempt. |
| `polarion_testcase_id_prefix` | Optional prefix for numeric testcase IDs only; no default. |
| `polarion_build_id` | Prow build ID; defaults to environment `BUILD_ID`. |
| `polarion_ocp_build` | Optional OCP build metadata, for example `v5.0.3`. |
| `polarion_ca_file` | Optional trusted CA bundle on the bastion. TLS verification stays enabled. |
| `polarion_http_timeout` | Per-request timeout in seconds, default `60`. |

The requested run ID defaults to `prow-<BUILD_ID>` and can be overridden with
`polarion_run_id`. Polarion may generate a different ID. The uploader validates
the creation response and uses the returned ID for every subsequent request,
verification and URL. The delivery receipt keeps `requested_run_id`, the actual
`test_run_id`, and `build_id` separately. The selected template must produce a run
with no initial records; the uploader checks this before inserting results.

Before removing a prior receipt or making an API request, the uploader
exclusively creates `<polarion_receipt_file>.attempt.json` with mode `0600` and
state `preparing`. Validation or read-only preflight failures release this claim.
Immediately before the create request, its state becomes `creation_requested`;
the actual run ID and URL are saved as `created` before uploading results. After
read-back verification its state becomes `confirmed` for complete coverage or
`incomplete` if some cases lacked IDs. Once creation may have been attempted,
the private file remains on the bastion after success or failure. A failed
delivery must never be inferred to have succeeded from this file alone.
A repeated invocation with the same receipt path refuses to create another run,
even if the previous create response was lost. There is no automatic resume.

Keep the same bastion and receipt path across retries and retain the attempt
record; deleting it, losing the directory, or changing the path bypasses this
local protection. After an ambiguous failure, inspect this record and Polarion
before deliberately starting a new attempt. A `creation_requested` record may
have no server ID even though Polarion created a run. Runs created by older
uploader versions have no attempt record and require manual reconciliation.

The default receipt path is `/tmp/polarion-<BUILD_ID>.json` on the bastion.
A verified receipt includes the actual run URL, state, run and build identities,
`record_count`, `unmapped_count` and `unmapped_failure_count` (failures plus
errors). The uploader prints this JSON on success under Ansible's `no_log`.
No receipt is issued for an unverified upload.

When `SHARED_DIR` is set, the playbook clears the previous CI export for this
build and writes `$SHARED_DIR/polarion-delivery-<BUILD_ID>.json` on the controller
only after validating the returned receipt. Both receipt files use mode `0600`.
A notification step should require matching build identity, accept only
`confirmed` or `incomplete` and show incomplete coverage with the run link.
It must never read the private attempt file or fall back to `/tmp/.polarion_url`.
Wiring the playbook and the notification consumer into Prow is separate work.

Run both offline test suites with synthetic inputs and a fake API.

```bash
python3 -m unittest discover -s tests -p 'test_*polarion*.py'
```

The uploader uses Python 3.9+ and its standard library. Conversion also requires
PyYAML on the bastion. The playbook requires Ansible 2.16 or later. The playbook copies the helper with mode `0700` and invokes
it directly. Its `#!/usr/bin/env python3` line selects Python, which must still
be installed on the bastion. The playbook sends the token through the command module's
protected standard input with `no_log`, not through task environment or command
arguments. Its private helper directory is cleaned up on success and failure.
For standalone use, the helper also accepts `POLARION_TOKEN` from its process
environment. The tests use synthetic reports and a fake API, so passing them
does not establish a successful live import.

## License

This project is licensed under the GPL v3.0 License - see the [LICENSE](LICENSE) file for details.

## Disclaimer

This automation framework is provided "as-is" and comes with no guarantees. Ensure thorough testing in your environment before deploying to production systems.

