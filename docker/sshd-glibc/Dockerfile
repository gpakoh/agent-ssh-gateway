FROM debian:bookworm-slim

ARG UV_VERSION=0.12.5

# glibc verifier-only executor. The Alpine executor cannot install
# manylinux wheels (torch has no musllinux builds), so projects whose
# requirements pull torch/sentence-transformers run here instead. This
# image deliberately carries no agent runtime (no agent CLI, node or
# JDK): it is a trusted verification plane only, sharing the Alpine
# executor's entrypoint, mcpuser trust boundary and hash-pinned
# verifier tools.
# OpenSSH rejects a locked shadow account even with a valid authorized
# key; use a non-crypt NP sentinel, as in docker/sshd/Dockerfile.
RUN apt-get update && apt-get install -y --no-install-recommends \
        openssh-server openssh-client git curl bash python3 python3-pip \
        ripgrep ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    python3 -m pip install --no-cache-dir --break-system-packages "uv==${UV_VERSION}" && \
    cp -L /usr/local/bin/uv /usr/bin/uv && \
    useradd -m -s /bin/bash mcpuser && \
    sed -i 's/^mcpuser:[^:]*:/mcpuser:NP:/' /etc/shadow && \
    mkdir -p /home/mcpuser/.ssh && \
    chmod 700 /home/mcpuser/.ssh && \
    mkdir -p /var/lib/mcp-agent/state /var/lib/mcp-agent/workspaces /var/lib/mcp-agent/sources && \
    chown -R mcpuser:mcpuser /var/lib/mcp-agent && \
    uv --version && \
    python3 --version

COPY verifier-requirements.txt /tmp/verifier-requirements.txt
RUN python3 -m pip install --no-cache-dir --break-system-packages \
        --require-hashes --no-deps --only-binary=:all: \
        -r /tmp/verifier-requirements.txt && \
    cp -L /usr/local/bin/ruff /usr/bin/ruff && \
    test -x /usr/bin/ruff && \
    test -x /usr/bin/uv && \
    install -d -m 0755 /usr/local/share/mcp-verifier /usr/local/share/mcp-verifier/ruff /usr/local/libexec/mcp-verifier && \
    install -m 0444 /tmp/verifier-requirements.txt /usr/local/share/mcp-verifier/ruff/requirements.txt && \
    sha256sum /usr/bin/ruff | cut -d' ' -f1 > /usr/local/share/mcp-verifier/ruff/binary.sha256 && \
    grep -Eq '^[0-9a-f]{64}$' /usr/local/share/mcp-verifier/ruff/binary.sha256 && \
    chmod 0444 /usr/local/share/mcp-verifier/ruff/binary.sha256 && \
    rm /tmp/verifier-requirements.txt && \
    ruff --version

COPY pytest-requirements.txt /tmp/pytest-requirements.txt
RUN python3 -m pip install --no-cache-dir --break-system-packages \
        --require-hashes --no-deps --only-binary=:all: \
        -r /tmp/pytest-requirements.txt && \
    rm /tmp/pytest-requirements.txt && \
    su -s /bin/bash mcpuser -c 'python3 -m pytest --version'

COPY --chmod=0444 locked-ruff-admission.py /usr/local/libexec/mcp-verifier/locked-ruff-admission.py
RUN su -s /bin/bash mcpuser -c '/usr/bin/python3 -I -S -B /usr/local/libexec/mcp-verifier/locked-ruff-admission.py --verify-image'

COPY authorized_keys /home/mcpuser/.ssh/authorized_keys
COPY entrypoint.sh /usr/local/bin/sshd-entrypoint

RUN chown -R mcpuser:mcpuser /home/mcpuser/.ssh && \
    chmod 600 /home/mcpuser/.ssh/authorized_keys && \
    mkdir -p /etc/ssh/hostkeys && \
    chmod 700 /etc/ssh/hostkeys && \
    chmod 755 /usr/local/bin/sshd-entrypoint && \
    echo "HostKey /etc/ssh/hostkeys/ssh_host_rsa_key" >> /etc/ssh/sshd_config && \
    echo "HostKey /etc/ssh/hostkeys/ssh_host_ecdsa_key" >> /etc/ssh/sshd_config && \
    echo "HostKey /etc/ssh/hostkeys/ssh_host_ed25519_key" >> /etc/ssh/sshd_config && \
    echo "PasswordAuthentication no" >> /etc/ssh/sshd_config && \
    echo "KbdInteractiveAuthentication no" >> /etc/ssh/sshd_config && \
    echo "PermitEmptyPasswords no" >> /etc/ssh/sshd_config && \
    echo "PubkeyAuthentication yes" >> /etc/ssh/sshd_config && \
    echo "AuthenticationMethods publickey" >> /etc/ssh/sshd_config && \
    git config --system safe.directory '*'

EXPOSE 2222

ENTRYPOINT ["/usr/local/bin/sshd-entrypoint"]
CMD ["/usr/sbin/sshd", "-D", "-p", "2222"]
