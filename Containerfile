FROM registry.access.redhat.com/ubi9/ubi

WORKDIR /eco-ci-cd

# https://docs.ansible.com/projects/ansible/latest/reference_appendices/config.html#envvar-ANSIBLE_ALLOW_BROKEN_CONDITIONALS
ENV ANSIBLE_ALLOW_BROKEN_CONDITIONALS=True

# Install required packages
# distro-sync first: CI builds swap the base image for ocp/ubi:9, which can ship a
# python3 newer than the one in the ubi-9 repos. Installing python3-devel then fails
# on the python3-libs version mismatch, so align python3 with the repo content first.
RUN dnf -y distro-sync --setopt=install_weak_deps=False python3 python3-libs \
    && dnf -y install --setopt=install_weak_deps=False --setopt=tsdocs=False \
    git \
    sshpass \
    python3 \
    python3-pip \
    python3-devel \
    python3-wheel \
    skopeo \
    && dnf clean all

# Copy python requirements file to /eco-ci-cd
COPY pip.txt .
# Install python dependencies
RUN python3 -m pip install --no-cache-dir -r pip.txt && \
    python3 -m pip cache purge

# Copy files affecting ansible-galaxy to /eco-ci-cd
COPY requirements.yml ansible.cfg /eco-ci-cd/
# Install collection requirements. They are sourced from git, not galaxy.ansible.com,
# and every transitive dependency is pinned in requirements.yml, hence --no-deps.
RUN GIT_CONFIG_COUNT=1 \
    GIT_CONFIG_KEY_0=advice.detachedHead \
    GIT_CONFIG_VALUE_0=false \
    ansible-galaxy collection install --no-cache --no-deps -r requirements.yml

# Copy application files to eco-ci-cd folder
COPY . .

# Set entrypoint to bash
ENTRYPOINT ["/bin/bash"]
