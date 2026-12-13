# Separate qualification image: never replaces the live SSHD service.
# The workflow accepts only the fixed registry namespace and an exact
# previously admitted SSHD OCI digest, not a mutable tag.
ARG SSHD_BASE=192.168.1.103:3005/gpakoh/ssh-gateway-sshd@sha256:23ae16e6d48ecad5cd942da7be7f1420ba98e6baa91589cdc9830936bf4e97f8
FROM ${SSHD_BASE}
ARG SSHD_BASE
WORKDIR /opt/mcp-wheelhouse-qualifier
COPY pyproject.toml uv.lock ./
COPY examples/mcp_server/agent_paths.py examples/mcp_server/agent_source_lifecycle.py examples/mcp_server/verifier_wheelhouse.py examples/mcp_server/verifier_wheelhouse_image.py ./examples/mcp_server/
# Acquisition and publication happen in the same disposable build layer:
# no staging bytes or producer venv are carried into the final image.
RUN chmod 0755 /opt/mcp-wheelhouse-qualifier /opt/mcp-wheelhouse-qualifier/examples /opt/mcp-wheelhouse-qualifier/examples/mcp_server && \
    timeout -k 10 1800 /usr/bin/python3 -B -m examples.mcp_server.verifier_wheelhouse_image publish /opt/mcp-wheelhouse-qualifier "$SSHD_BASE"

# Install the exact verified graph once at its final path. Consumers reuse
# this immutable image layer; no dependency copy or installation on a hit.
RUN timeout -k 10 300 /usr/bin/python3 -B -m examples.mcp_server.verifier_wheelhouse_image publish-installed "$SSHD_BASE"

# Separate build-only dependency: not part of the installed runtime graph.
# The requirements hash is checked by pip at acquisition and again by
# the unprivileged consumer against the fixed helper contract.
COPY docker/verifier-wheelhouse/build-requirements.txt /opt/mcp-verifier/editable-build/requirements.txt
RUN install -d -m 0755 /opt/mcp-verifier/editable-build/wheels && \
    PIP_CONFIG_FILE=/dev/null timeout -k 10 180 /usr/bin/python3 -m pip --isolated download \
        --no-cache-dir --no-deps --only-binary=:all: --require-hashes \
        --index-url https://pypi.org/simple \
        --dest /opt/mcp-verifier/editable-build/wheels \
        -r /opt/mcp-verifier/editable-build/requirements.txt && \
    chmod 0444 /opt/mcp-verifier/editable-build/requirements.txt /opt/mcp-verifier/editable-build/wheels/*.whl && \
    chmod 0555 /opt/mcp-verifier/editable-build /opt/mcp-verifier/editable-build/wheels
# Git checkout modes depend on the CI runner umask. The consumer requires
# root-owned inputs without group/other write bits. Normalize only unsafe
# modes in this late layer, leaving expensive acquisition layers reusable.
RUN for input in pyproject.toml uv.lock; do \
        test -f "$input" && test ! -L "$input" && test "$(stat -c %u "$input")" = 0 || exit 1; \
        mode="$(stat -c %a "$input")"; \
        if [ "$((0$mode & 022))" -ne 0 ]; then chmod go-w "$input" || exit 1; fi; \
    done && \
    printf '%s\n' "$SSHD_BASE" > base-reference && chmod 0444 base-reference
COPY --chmod=0444 examples/mcp_server/verifier_editable_image.py ./examples/mcp_server/
# Keep qualification of the actual dispatcher in the late code-only layer.
COPY --chmod=0444 examples/mcp_server/candidate_verifier.py examples/mcp_server/registered_source_clone.py examples/mcp_server/git_trust.py examples/mcp_server/tool_results.py ./examples/mcp_server/
