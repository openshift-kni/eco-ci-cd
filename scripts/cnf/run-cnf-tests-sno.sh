#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

readonly REPO_DIR="${HOME}/src/eco-ci-cd"
readonly PLAYBOOK="playbooks/cnf/deploy-run-cnf-tests-script.yaml"
readonly INVENTORY_SOURCE="inventories/cnf/run-tests.yaml"
readonly ANSIBLE_IMAGE='quay.io/telcov10n-ci/eco-ci-cd:latest'
readonly DEFAULT_KUBECONFIG="${HOME}/project/generated/kni-qe-136/auth/kubeconfig"
readonly DEFAULT_RUN_ROOT="${HOME}/project/sno-cnf-tests-manual"
readonly CNF_TEST_RUN_ROOT="${CNF_TEST_RUN_ROOT:-${DEFAULT_RUN_ROOT}}"
readonly CNF_SNO_SOURCE_REF="${CNF_SNO_SOURCE_REF:-67c49231f2f91f65a02442c4dd583b514ccad89b}"
readonly CNF_SNO_SOURCE_REPO="${CNF_SNO_SOURCE_REPO:-${CNF_TEST_RUN_ROOT}/native-sno-${CNF_SNO_SOURCE_REF}.git}"
readonly CNF_SNO_GO_ROOT="${CNF_SNO_GO_ROOT:-${HOME}/go/pkg/mod/golang.org/toolchain@v0.0.1-go1.26.0.linux-amd64}"
readonly CNF_PULL_SECRET_FILE="${CNF_PULL_SECRET_FILE:-}"
readonly CNF_SNO_KUBECONFIG="${CNF_SNO_KUBECONFIG:-${DEFAULT_KUBECONFIG}}"
readonly CNF_SNO_FEATURES="${CNF_SNO_FEATURES:-sctp|sriov|dpdk|vrf|ovs_qos|metallb|multinetworkpolicy}"
readonly CNF_SNO_INTERFACES="${CNF_SNO_INTERFACES:-ens7f0np0,ens7f3np3}"
readonly CNF_SNO_PERF_PROFILE="${CNF_SNO_PERF_PROFILE:-openshift-node-performance-profile}"
readonly CNF_INTERNAL_CONTAINER_REGISTRY_NAME="${CNF_INTERNAL_CONTAINER_REGISTRY_NAME:-registry.stage.redhat.io}"
readonly CNF_DISCONNECTED_REGISTRY_URL="${CNF_DISCONNECTED_REGISTRY_URL:-disconnected.registry.local}"
readonly CNF_DISCONNECTED_REGISTRY_PORT="${CNF_DISCONNECTED_REGISTRY_PORT:-5000}"
readonly CNF_DEST_TLS_VERIFY="${CNF_DEST_TLS_VERIFY:-false}"
readonly CNF_TESTS_SKIP="${CNF_TESTS_SKIP:-}"
# Temporarily exclude DPDK in the SNO lane, without changing the shared runner.
readonly CNF_SNO_TESTS_SKIP="${CNF_TESTS_SKIP:+${CNF_TESTS_SKIP}|}[[]dpdk[]]"
readonly CNF_GINKGO_ADDITIONAL_PARAMS="${CNF_GINKGO_ADDITIONAL_PARAMS:-}"
readonly CNF_WORKER_ROLE='workercnf'
readonly ACTION="${1:-}"

usage() {
    cat <<EOF
Usage: $0 --check
       $0 --confirm

--check    Check the SNO playbook prerequisites and run Ansible syntax validation.
--confirm  Run the existing CNF suites through the shared Ansible playbook.

The run uses a fresh directory under:
  ${CNF_TEST_RUN_ROOT}
Results and failure artifacts are retained there; this script does not clean
up prior runs. The SNO-specific Ansible path must already be present in
${REPO_DIR}.

For --confirm, set CNF_PULL_SECRET_FILE to the path of your private
OpenShift pull-secret JSON file (mode 0600). The script encodes it for
Ansible without printing or putting the secret on the command line.
The native SNO source defaults to commit ${CNF_SNO_SOURCE_REF} in
${CNF_SNO_SOURCE_REPO}. Override CNF_SNO_SOURCE_REF and/or
CNF_SNO_SOURCE_REPO to select another pinned bare Git repository under
CNF_TEST_RUN_ROOT. No branch fallback or upstream rewriting is allowed.

Registry defaults for this SNO are registry.stage.redhat.io (source) and
disconnected.registry.local:5000 (mirror destination). Override them only
if your registry configuration differs.

Optional settings:
  CNF_SNO_KUBECONFIG, CNF_SNO_FEATURES, CNF_SNO_INTERFACES,
  CNF_SNO_PERF_PROFILE, CNF_TEST_RUN_ROOT, CNF_TESTS_SKIP,
  CNF_GINKGO_ADDITIONAL_PARAMS, CNF_PULL_SECRET_FILE,
  CNF_INTERNAL_CONTAINER_REGISTRY_NAME, CNF_DISCONNECTED_REGISTRY_URL,
  CNF_DISCONNECTED_REGISTRY_PORT, CNF_DEST_TLS_VERIFY, CNF_SNO_GO_ROOT
EOF
}

if [[ "$ACTION" == '--help' || "$ACTION" == '-h' ]]; then
    usage
    exit 0
fi
if [[ "$#" -ne 1 || ( "$ACTION" != '--check' && "$ACTION" != '--confirm' ) ]]; then
    usage >&2
    exit 2
fi

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

for required_path in \
    "$REPO_DIR" \
    "$REPO_DIR/$PLAYBOOK" \
    "$REPO_DIR/$INVENTORY_SOURCE" \
    /usr/local/go/bin/go \
    "$CNF_SNO_KUBECONFIG"; do
    [[ -r "$required_path" ]] || fail "Required path is missing or unreadable: $required_path"
done

required_sno_files=(
    "$REPO_DIR/playbooks/cnf/tasks/run-cnf-tests-sno.yaml"
    "$REPO_DIR/scripts/cnf/merge_sno_cnf_junit.py"
)
for required_path in "${required_sno_files[@]}"; do
    [[ -r "$required_path" ]] || fail "The checkout lacks the amended SNO runner file: $required_path. Update ${REPO_DIR} before running."
done

grep -Fq 'cnf_execute_tests_in_playbook: false' "$REPO_DIR/$PLAYBOOK" ||
    fail 'The shared playbook does not have the opt-in SNO execution default.'
grep -Fq 'cnf_isolate_multinetworkpolicy: false' "$REPO_DIR/$PLAYBOOK" ||
    fail 'The shared playbook does not have the opt-in fixture-isolation default.'
grep -Fq 'Clone the pinned native SNO CNF test revision' "$REPO_DIR/$PLAYBOOK" ||
    fail 'The shared playbook does not require a pinned native SNO revision.'
grep -Fq 'include_tasks: tasks/run-cnf-tests-sno.yaml' "$REPO_DIR/$PLAYBOOK" ||
    fail 'The shared playbook does not include the SNO execution tasks.'

command -v podman >/dev/null || fail 'podman is not installed or not on PATH.'
command -v python3 >/dev/null || fail 'python3 is required to create a safely quoted Ansible extra-vars file.'
command -v make >/dev/null || fail 'make is required by the CNF submodule preparation.'
readonly HOST_MAKE="$(command -v make)"
[[ -x "$HOME/.local/bin/oc" ]] || fail "oc is missing or not executable: $HOME/.local/bin/oc"
podman image exists "$ANSIBLE_IMAGE" ||
    fail "Required Ansible image is not present locally: $ANSIBLE_IMAGE"

validate_features() {
    local feature
    local has_sctp=false
    local -A seen=()
    local -a features=()
    [[ -n "$CNF_SNO_FEATURES" ]] || fail 'CNF_SNO_FEATURES must not be empty.'
    IFS='|' read -r -a features <<< "$CNF_SNO_FEATURES"
    for feature in "${features[@]}"; do
        case "$feature" in
            sctp|sriov|dpdk|vrf|ovs_qos|metallb|multinetworkpolicy) ;;
            *) fail "Unsupported SNO feature in CNF_SNO_FEATURES: $feature" ;;
        esac
        [[ -z "${seen[$feature]+present}" ]] || fail "Duplicate feature in CNF_SNO_FEATURES: $feature"
        seen[$feature]=1
        [[ "$feature" == sctp ]] && has_sctp=true
    done
    [[ "$has_sctp" == true ]] ||
        fail 'The SNO feature list must include sctp; DPDK-only runs are disabled.'
}

validate_interfaces() {
    local interface
    local -A seen=()
    local -a interfaces=()
    [[ -n "$CNF_SNO_INTERFACES" && "$CNF_SNO_INTERFACES" != ,* && \
        "$CNF_SNO_INTERFACES" != *, && "$CNF_SNO_INTERFACES" != *,,* ]] ||
        fail 'CNF_SNO_INTERFACES must be a comma-separated list of interface names.'
    IFS=',' read -r -a interfaces <<< "$CNF_SNO_INTERFACES"
    for interface in "${interfaces[@]}"; do
        [[ "$interface" =~ ^[a-zA-Z0-9_.-]{1,15}$ ]] ||
            fail "Invalid interface name in CNF_SNO_INTERFACES: $interface"
        [[ -z "${seen[$interface]+present}" ]] || fail "Duplicate interface in CNF_SNO_INTERFACES: $interface"
        seen[$interface]=1
    done
}

validate_features
validate_interfaces
[[ "$CNF_DEST_TLS_VERIFY" == true || "$CNF_DEST_TLS_VERIFY" == false ]] ||
    fail "CNF_DEST_TLS_VERIFY must be true or false."

readonly KUBECONFIG="$(realpath -e -- "$CNF_SNO_KUBECONFIG")"
readonly REPO_DIR_REAL="$(realpath -e -- "$REPO_DIR")"
readonly CNF_TEST_RUN_ROOT_REAL="$(realpath -m -- "$CNF_TEST_RUN_ROOT")"
[[ "$CNF_TEST_RUN_ROOT_REAL" == "$CNF_TEST_RUN_ROOT" ]] ||
    fail 'CNF_TEST_RUN_ROOT must not contain symlinked path components.'
[[ "$CNF_TEST_RUN_ROOT_REAL" == "$HOME"/* ]] ||
    fail 'CNF_TEST_RUN_ROOT must be located below HOME.'
[[ ! "$CNF_TEST_RUN_ROOT_REAL" =~ (^|/)\.\.?(/|$) ]] ||
    fail 'CNF_TEST_RUN_ROOT must not contain dot or parent-directory components.'
[[ "$CNF_TEST_RUN_ROOT_REAL" =~ ^/[a-zA-Z0-9._/-]+$ ]] ||
    fail 'CNF_TEST_RUN_ROOT may contain only letters, digits, dots, underscores, hyphens, and slashes.'

TEMP_DIR="$(mktemp -d "${HOME}/.cache/cnf-tests-sno.XXXXXX")"
cleanup() {
    rm -rf -- "$TEMP_DIR"
}
trap cleanup EXIT
mkdir -p "$TEMP_DIR/inventory/group_vars" "$TEMP_DIR/inventory/host_vars" "$TEMP_DIR/host-tools"
install -m 0755 "$HOST_MAKE" "$TEMP_DIR/host-tools/make"
cp -- "$REPO_DIR_REAL/$INVENTORY_SOURCE" "$TEMP_DIR/inventory/run-tests.yaml"
chmod 0600 "$TEMP_DIR/inventory/run-tests.yaml"

if [[ "$ACTION" == '--confirm' ]]; then
    [[ "$CNF_SNO_SOURCE_REF" =~ ^[0-9a-f]{40}$ ]] ||
        fail 'CNF_SNO_SOURCE_REF must be the full commit SHA of the native SNO suite.'
    [[ "$CNF_SNO_SOURCE_REPO" == "$CNF_TEST_RUN_ROOT_REAL"/* &&
        -d "$CNF_SNO_SOURCE_REPO" && -r "$CNF_SNO_SOURCE_REPO/HEAD" && ! -L "$CNF_SNO_SOURCE_REPO" ]] ||
        fail 'CNF_SNO_SOURCE_REPO must be a readable bare Git repository below CNF_TEST_RUN_ROOT.'
    [[ "$(realpath -e -- "$CNF_SNO_SOURCE_REPO")" == "$CNF_SNO_SOURCE_REPO" ]] ||
        fail 'CNF_SNO_SOURCE_REPO must not contain symlinked path components.'
    [[ "$(git -C "$CNF_SNO_SOURCE_REPO" rev-parse --is-bare-repository)" == true ]] ||
        fail 'CNF_SNO_SOURCE_REPO must be a bare Git repository.'
    git -C "$CNF_SNO_SOURCE_REPO" cat-file -e "${CNF_SNO_SOURCE_REF}^{commit}" ||
        fail 'CNF_SNO_SOURCE_REF is absent from the bare Git repository.'
    [[ -x "$CNF_SNO_GO_ROOT/bin/go" && -d "$CNF_SNO_GO_ROOT/src" ]] ||
        fail 'CNF_SNO_GO_ROOT must contain an executable Go toolchain.'
    readonly CNF_SNO_GO_ROOT_REAL="$(realpath -e -- "$CNF_SNO_GO_ROOT")"
    [[ "$("$CNF_SNO_GO_ROOT_REAL/bin/go" version)" == *'go1.26'* ]] ||
        fail 'The pinned SNO source requires Go 1.26.'
    [[ -n "$CNF_PULL_SECRET_FILE" ]] ||
        fail "Set CNF_PULL_SECRET_FILE to your private pull-secret JSON file."
    [[ "$CNF_PULL_SECRET_FILE" == /* ]] ||
        fail "CNF_PULL_SECRET_FILE must be an absolute path."
    [[ -f "$CNF_PULL_SECRET_FILE" && -r "$CNF_PULL_SECRET_FILE" && ! -L "$CNF_PULL_SECRET_FILE" ]] ||
        fail "Pull-secret file is missing, unreadable, or a symlink: $CNF_PULL_SECRET_FILE"
    secret_mode="$(stat -c '%a' -- "$CNF_PULL_SECRET_FILE")"
    (( (8#$secret_mode & 077) == 0 )) ||
        fail "Pull-secret file must not be accessible by group or other users (chmod 0600)."
    readonly PULL_SECRET_FILE_REAL="$(realpath -e -- "$CNF_PULL_SECRET_FILE")"
fi

RUN_ID=''
CNF_TEST_DIR=''
if [[ "$ACTION" == '--confirm' ]]; then
    RUN_ID="$(date +%s)-$(cat /proc/sys/kernel/random/uuid)"
    CNF_TEST_DIR="${CNF_TEST_RUN_ROOT_REAL}/${RUN_ID}"
    [[ ! -e "$CNF_TEST_DIR" ]] || fail "Refusing to reuse an existing run directory: $CNF_TEST_DIR"
fi

EXTRA_VARS_FILE="$TEMP_DIR/extra-vars.json"
if [[ "$ACTION" == '--check' ]]; then
    CNF_KUBECONFIG="$KUBECONFIG" python3 - "$EXTRA_VARS_FILE" <<'PY'
import json
import os
import sys

with open(sys.argv[1], "w", encoding="utf-8") as variables_file:
    json.dump(
        {
            "kubeconfig": os.environ["CNF_KUBECONFIG"],
            "cnf_execute_tests_in_playbook": False,
            "cnf_isolate_multinetworkpolicy": False,
        },
        variables_file,
    )
PY
else
    CNF_KUBECONFIG="$KUBECONFIG" \
    CNF_TEST_DIR="$CNF_TEST_DIR" \
    CNF_FEATURES="$CNF_SNO_FEATURES" \
    CNF_INTERFACES="$CNF_SNO_INTERFACES" \
    CNF_PERF_PROFILE="$CNF_SNO_PERF_PROFILE" \
    ANSIBLE_CNF_TESTS_SKIP="$CNF_SNO_TESTS_SKIP" \
    CNF_GINKGO_PARAMS="$CNF_GINKGO_ADDITIONAL_PARAMS" \
    CNF_SOURCE_REGISTRY="$CNF_INTERNAL_CONTAINER_REGISTRY_NAME" \
    CNF_MIRROR_REGISTRY_HOST="$CNF_DISCONNECTED_REGISTRY_URL" \
    CNF_MIRROR_REGISTRY_PORT="$CNF_DISCONNECTED_REGISTRY_PORT" \
    CNF_MIRROR_TLS_VERIFY="$CNF_DEST_TLS_VERIFY" \
    CNF_PINNED_SOURCE_REPO="file://${CNF_SNO_SOURCE_REPO}" \
    CNF_PINNED_SOURCE_REF="$CNF_SNO_SOURCE_REF" \
    ANSIBLE_PULL_SECRET_FILE="$PULL_SECRET_FILE_REAL" \
    python3 - "$EXTRA_VARS_FILE" <<'PY'
import base64
import json
import os
from pathlib import Path
import sys

pull_secret_raw = Path(os.environ["ANSIBLE_PULL_SECRET_FILE"]).read_bytes()
try:
    pull_secret_json = json.loads(pull_secret_raw)
except (UnicodeDecodeError, json.JSONDecodeError):
    raise SystemExit("CNF_PULL_SECRET_FILE must contain valid JSON.")
if not isinstance(pull_secret_json, dict) or not isinstance(pull_secret_json.get("auths"), dict) or not pull_secret_json["auths"]:
    raise SystemExit("CNF_PULL_SECRET_FILE must contain a non-empty auths object.")

with open(sys.argv[1], "w", encoding="utf-8") as variables_file:
    json.dump(
        {
            "kubeconfig": os.environ["CNF_KUBECONFIG"],
            "cnf_test_dir": os.environ["CNF_TEST_DIR"],
            "cnftests_git_dest": "cnf-features-deploy",
            "cnf_test_repo": os.environ["CNF_PINNED_SOURCE_REPO"],
            "cnf_test_git_ref": os.environ["CNF_PINNED_SOURCE_REF"],
            "cnf_sno_go_bin": "/opt/sno-go/bin",
            "features": os.environ["CNF_FEATURES"],
            "role_worker_cnf": "workercnf",
            "sctp_host_non_cnf_workers": False,
            "ginkgo_additional_params": os.environ["CNF_GINKGO_PARAMS"],
            "cnf_tests_skip": os.environ["ANSIBLE_CNF_TESTS_SKIP"],
            "cnf_interfaces": os.environ["CNF_INTERFACES"],
            "cnf_test_perf_test_profile": os.environ["CNF_PERF_PROFILE"],
            "cluster_disconnected": True,
            "use_pull_secret": True,
            "oo_install_ns": "metallb-system",
            "cnf_execute_tests_in_playbook": True,
            "cnf_isolate_multinetworkpolicy": True,
            "internal_container_registry_name": os.environ["CNF_SOURCE_REGISTRY"],
            "disconnected_registry_url": os.environ["CNF_MIRROR_REGISTRY_HOST"],
            "disconnected_registry_port": os.environ["CNF_MIRROR_REGISTRY_PORT"],
            "dest_tls_verify": os.environ["CNF_MIRROR_TLS_VERIFY"].lower() == "true",
            "pull_secret_string": base64.b64encode(pull_secret_raw).decode("ascii"),
        },
        variables_file,
    )
PY
fi
chmod 0600 "$EXTRA_VARS_FILE"

run_ansible() {
    local -a extra_mounts=()
    if [[ "$ACTION" == '--confirm' && "$#" -eq 0 ]]; then
        extra_mounts+=(
            --volume "$CNF_TEST_RUN_ROOT_REAL:$CNF_TEST_RUN_ROOT_REAL:rw"
            --volume "$CNF_SNO_GO_ROOT_REAL:/opt/sno-go:ro"
        )
    fi
    podman run --rm --pull=never \
        --network host \
        --security-opt label=disable \
        --volume "$REPO_DIR_REAL:/eco-ci-cd:ro" \
        --volume "$HOME/.local/bin:/opt/host-bin:ro" \
        --volume /usr/local/go:/usr/local/go:ro \
        --volume "$KUBECONFIG:$KUBECONFIG:ro" \
        --volume "$TEMP_DIR:/tmp/cnf-tests-sno:ro" \
        "${extra_mounts[@]}" \
        --workdir /eco-ci-cd \
        "$ANSIBLE_IMAGE" \
        -c 'export PATH="/opt/sno-go/bin:/opt/host-bin:/tmp/cnf-tests-sno/host-tools:/usr/local/go/bin:$PATH"; make --version >/dev/null; command -v go >/dev/null; oc version --client >/dev/null; exec "$@"' bash ansible-playbook \
        --inventory /tmp/cnf-tests-sno/inventory/run-tests.yaml \
        --connection local \
        --extra-vars @/tmp/cnf-tests-sno/extra-vars.json \
        "$@" \
        "$PLAYBOOK"
}

printf 'Syntax-checking the shared SNO CNF playbook from %s...\n' "$REPO_DIR_REAL"
run_ansible --syntax-check
if [[ "$ACTION" == '--check' ]]; then
    echo 'Syntax check passed; no cluster operations or test suites were run.'
    exit 0
fi

mkdir -p -- "$CNF_TEST_RUN_ROOT_REAL"
mkdir -- "$CNF_TEST_DIR"
printf 'Running the existing SNO CNF suites; preserving results under:\n  %s\n' "$CNF_TEST_DIR"
run_ansible
