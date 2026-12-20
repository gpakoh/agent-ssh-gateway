FROM alpine:3.22.7

ARG OPENCODE_VERSION=1.18.16
ARG UV_VERSION=0.12.5
ARG NODEJS_APK_VERSION=22.23.5-r0
ARG NPM_APK_VERSION=11.6.4-r0
ARG OPENJDK17_APK_VERSION=17.0.19_p10-r0

# python3: the generated agent script (agent_tools.py) runs python3 heredocs
# on the SSH target for proxy lease (fetch) and limit reporting (report).
# opencode: pinned release v1.18.16 is the reproducible bootstrap seed. The
# production runner copies it into agent_runtime, runs the serialized daily
# upgrade gate, and selects the unattended flag supported by the upgraded CLI.
# Download the seed artifact directly so retries cover the actual binary archive
# than only a mutable bootstrap installer. Alpine uses musl; x64 without AVX2
# uses the baseline artifact, matching OpenCode's official installer selection.
# Install into /usr/local/bin so `command -v opencode` resolves for mcpuser's
# SSH session without depending on root's untraversable home directory.
# uv: installed inside the retryable build layer instead of copied from an
# external uv OCI stage, so CI does not fail before retries/proxy args can apply
# while fetching an anonymous registry metadata token.
# ripgrep: OpenCode's repo tools (grep/search) shell out to `rg`; the agent's
# SSH session needs the binary on PATH to search the executor workspace.
# nodejs/npm: the identical SHA-pinned SSHD image is used for both OpenCode
# execution and trusted candidate verification (MCP_VERIFIER_IMAGE). Pin the
# Alpine 3.22 Node 22/npm package versions and assert the major at build time;
# JS/Astro checks must not fail because either trusted execution plane lacks npm.
# OpenJDK 17 JDK is required by trusted Gradle checks for Android candidates.
# This same image is used by OpenCode execution and candidate verification; pin
# the Alpine package and assert both runtime and compiler majors during build.
# OpenSSH rejects a locked shadow account even if it has a valid authorized key.
# Use a non-crypt NP shadow sentinel: account stays enabled for public-key auth
# without provisioning an actual password or usable password hash.
RUN apk add --no-cache openssh-server openssh-client-default git curl bash python3 py3-pip ripgrep gcompat \
        "nodejs=${NODEJS_APK_VERSION}" "npm=${NPM_APK_VERSION}" "openjdk17-jdk=${OPENJDK17_APK_VERSION}" && \
    test "$(node -p 'process.versions.node.split(".")[0]')" = "22" && \
    node --version && npm --version && \
    java -version 2>&1 | grep -Eq 'version "17([.]|")' && \
    javac -version 2>&1 | grep -Eq 'javac 17([.]|$)' && \
    python3 -m pip install --no-cache-dir --break-system-packages "uv==${UV_VERSION}" && \
    adduser -D mcpuser && \
    sed -i 's/^mcpuser:[^:]*:/mcpuser:NP:/' /etc/shadow && \
    mkdir -p /home/mcpuser/.ssh && \
    chmod 700 /home/mcpuser/.ssh && \
    case "$(uname -m)" in \
        x86_64) opencode_arch=x64 ;; \
        aarch64|arm64) opencode_arch=arm64 ;; \
        *) echo "Unsupported OpenCode architecture: $(uname -m)" >&2; exit 1 ;; \
    esac && \
    opencode_target="linux-${opencode_arch}" && \
    if [ "$opencode_arch" = "x64" ] && ! grep -qwi avx2 /proc/cpuinfo 2>/dev/null; then \
        opencode_target="${opencode_target}-baseline"; \
    fi && \
    opencode_target="${opencode_target}-musl" && \
    curl --retry 5 --retry-all-errors --connect-timeout 15 -fL \
        -o /tmp/opencode.tar.gz \
        "https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/opencode-${opencode_target}.tar.gz" && \
    tar -xzf /tmp/opencode.tar.gz -C /tmp && \
    install -Dm 0755 /tmp/opencode /usr/local/bin/opencode && \
    rm -f /tmp/opencode.tar.gz /tmp/opencode && \
    uv --version && \
    opencode --version && \
    mkdir -p /var/lib/mcp-agent/state /var/lib/mcp-agent/workspaces /var/lib/mcp-agent/sources && \
    chown -R mcpuser:mcpuser /var/lib/mcp-agent

# Standalone CI-style Ruff checks must also run in the exact trusted
# verifier image, without resolving/downloading a tool at check time.
COPY verifier-requirements.txt /tmp/verifier-requirements.txt
RUN python3 -m pip install --no-cache-dir --break-system-packages \
        --require-hashes --no-deps --only-binary=:all: \
        -r /tmp/verifier-requirements.txt && \
    test "$(command -v ruff)" = /usr/bin/ruff && \
    test "$(command -v uv)" = /usr/bin/uv && \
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
    su -s /bin/sh mcpuser -c 'python3 -m pytest --version'

COPY --chmod=0444 locked-ruff-admission.py /usr/local/libexec/mcp-verifier/locked-ruff-admission.py
# Check the final receipt as the same unprivileged user before the
# immutable-image offline smoke. Fail at the exact artifact predicate.
RUN su -s /bin/sh mcpuser -c '/usr/bin/python3 -I -S -B /usr/local/libexec/mcp-verifier/locked-ruff-admission.py --verify-image'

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
    echo "SetEnv JAVA_HOME=/usr/lib/jvm/java-17-openjdk ANDROID_HOME=/opt/android-sdk ANDROID_SDK_ROOT=/opt/android-sdk PATH=/usr/lib/jvm/java-17-openjdk/bin:/opt/android-sdk/platform-tools:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" >> /etc/ssh/sshd_config && \
    git config --system safe.directory '*'

# Executor identity is its immutable registry digest, not an application
# release SHA or wall-clock build time. CI still builds and smoke-tests the
# exact artifact, publishes it under the release tag and records its digest
# in LKG. Do not introduce release-only metadata that churns the verifier base.
ENV JAVA_HOME=/usr/lib/jvm/java-17-openjdk \
    ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    PATH="/usr/lib/jvm/java-17-openjdk/bin:/opt/android-sdk/platform-tools:${PATH}"
EXPOSE 2222

ENTRYPOINT ["/usr/local/bin/sshd-entrypoint"]
CMD ["/usr/sbin/sshd", "-D", "-p", "2222"]
