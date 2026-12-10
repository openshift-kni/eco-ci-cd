.PHONY: test test-local clean help

# Absolute path to the eco-ci-cd root (4 levels up from the role dir)
ECO_CI_CD_ROOT := $(shell cd ../../../.. && pwd)

test:
	@echo "=========================================="
	@echo "  Running ztp_siteconfig_generator tests"
	@echo "=========================================="
	@podman run --rm --platform linux/amd64 \
		-v $(ECO_CI_CD_ROOT):/eco-ci-cd:Z \
		-w /eco-ci-cd/playbooks/telco-kpis/roles/ztp_siteconfig_generator \
		-e ANSIBLE_ROLES_PATH=/eco-ci-cd/playbooks/telco-kpis/roles \
		-e ANSIBLE_STDOUT_CALLBACK=default \
		--entrypoint /bin/sh \
		quay.io/telcov10n-ci/eco-ci-cd:latest \
		-c "ansible-playbook -i localhost, -c local molecule/default/test.yml"

# Same suite with the local ansible-playbook (no container)
test-local:
	@ANSIBLE_STDOUT_CALLBACK=default ansible-playbook -i localhost, -c local molecule/default/test.yml

clean:
	@rm -rf /tmp/molecule-ztp-siteconfig
	@echo "Cleaned molecule workspace"

help:
	@echo "ztp_siteconfig_generator tests"
	@echo ""
	@echo "  make test        Run the suite in the eco-ci-cd container"
	@echo "  make test-local  Run the suite with the local ansible-playbook"
	@echo "  make clean       Remove /tmp/molecule-ztp-siteconfig"
