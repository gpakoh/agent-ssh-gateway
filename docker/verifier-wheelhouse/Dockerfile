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
