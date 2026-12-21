# Web SSH Gateway — Deployment Guide (Example)

## Overview
Deploy Web SSH Gateway behind an Nginx reverse proxy with optional SSO/mTLS.

> Replace all `example.com`, `10.0.0.x`, and `10.0.1.x` values with your actual infrastructure.

---

## Architecture

```
[Client] → Nginx (:443, SSL)
    → Authelia / SSO auth check (optional)
        → Proxy Pass → <ip-address>:8085 (Docker host)
            → FastAPI + Paramiko → SSH Target Server
```

---

## Step 1: Prepare Docker Host

```bash
# Create required Docker networks
docker network create --driver macvlan \
  --subnet=<ip-address> --gateway=<ip-address> \
  -o parent=eth0 proxy_net
docker network create internal_net
```

## Step 2: Build and Start

```bash
# On Docker host
cd /path/to/web-ssh-gateway

# Create .env with your secrets
cp .env.example .env

# Build and start
docker compose -f docker/docker-compose.yml up -d --build

# Verify
curl http://localhost:8085/health
```

## Step 3: Configure Nginx

See `nginx-gateway.conf.example` for a sample SSL + mTLS configuration.

## Step 4: Security Checklist

- [ ] Generate strong API_KEY (64+ random chars)
- [ ] Generate Fernet ENCRYPTION_KEY
- [ ] Configure ALLOWED_CLIENT_CIDRS to your network
- [ ] Set SSH_STRICT_HOST_KEY_CHECKING=true
- [ ] Rotate all secrets before production
- [ ] Enable mTLS or SSO for internet-facing deployments
- [ ] Configure target allowlist (ALLOWED_TARGET_CIDRS)

## Private MCP host proxy

Use exactly one owner for the private MCP address:

- Host-owned mode: the host owns `MCP_BIND_HOST`, Docker publishes the container
  port on `127.0.0.1`, and `MCP_STREAMABLE_HTTP_MACVLAN_NETWORK` stays unset.
  Install `deploy/mcp-private-proxy.service` together with
  `scripts/ensure-mcp-private-address.sh` and `scripts/mcp-private-proxy.py`;
  the unit reapplies the host address before each start, so a reboot cannot
  leave the proxy without its bind address.
- Legacy macvlan mode: the container owns `MCP_BIND_HOST` via
  `MCP_STREAMABLE_HTTP_MACVLAN_NETWORK`; do not run a host proxy on that address.

Mixing the two modes makes a deploy move the address into the container while
the proxy still tries to bind it, which leaves the proxy in a restart loop.
Browser clients also require `Access-Control-Expose-Headers: Mcp-Session-Id`;
both the MCP server middleware and the proxy emit it.

### Full access through the host proxy

Full (administrative, Bearer-only) access works in host-proxy mode without
any macvlan attachment:

- Set `MCP_PRIVATE_FULL_BRIDGE_ENABLED=true` in `docker/.env` and leave
  `MCP_STREAMABLE_HTTP_MACVLAN_NETWORK`, `MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS`
  and `MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP` unset/empty
  (`MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE=readonly`).
- `scripts/deploy-from-registry.sh` then applies
  `docker/compose.private-mcp-full.example.yml` directly on the base stack.
  That overlay carries no network attachment and clears the trusted-IP
  settings explicitly, so the container keeps publishing only on
  `127.0.0.1:8087` and the host proxy forwards to it.
- The overlay reuses the OAuth admin plane's secrets and mounts (Docker
  socket, workspace RW, `mcp-postgres`, SSH keys, `MCP_TOKEN_SCOPES=full`);
  deploy fails closed (`compose config -q`) if any required variable is
  missing. Rollback restores the base stack only — never the full overlay.

---

## Troubleshooting

| Problem | Solution |
|---------|----------|
| Container won't start | Check `docker compose logs` |
| 502 Bad Gateway | Verify container IP is reachable from Nginx host |
| WebSocket disconnects | Check Upgrade/Connection headers in Nginx config |
| SSH connection fails | Target must allow SSH from Docker host network |


## Explicit manual CI redeploy on Gitea

For operator configuration changes (for example a locally registered deployment
contract), use the existing **CI** workflow's `workflow_dispatch` event on
the protected `master` branch, with the required string input
`expected_sha` equal to the exact current lowercase 40-hex master commit.
The manual path intentionally **rebuilds and smoke-tests the images**, publishes
the verified image IDs, then uses the same deployment, LKG rollback and
post-deploy host-smoke stages as a normal master push. It is not a request
to deploy an arbitrary older commit, arbitrary image or caller-provided command.
No secrets or host-specific settings are accepted as dispatch inputs.

The existing repository administrator and branch protections still apply.
The initial scope job verifies the event, exact checkout and fetched master
tip; the build and deploy jobs independently re-read the remote master before
registry access, publication and deployment. Master pushes and manual runs
share the same non-cancelling workflow concurrency group. A changed or
unavailable remote tip fails closed. These checks are bounded observations,
not an atomic lock on the remote Git ref; a newer master push still receives
its own serialized release run. The manual path is disabled on GitHub-hosted
infrastructure, and PR runs never receive registry publishing authority.

With Gateway's `gitea_dispatch_workflow` tool, select the registered repository,
`.github/workflows/ci.yml`, ref `refs/heads/master`, the current
`expected_ref_sha`, and inputs `{"expected_sha":"<same master SHA>"}`.
Use a unique operation key and a clear reason. Validate using dry_run first,
then dispatch the same reviewed request. A dispatch receipt is not a successful
deploy; inspect the exact run's build, deploy and host-smoke jobs and independently
verify the live Gateway/MCP build and required operator configuration.
An ambiguous dispatch must be reconciled via its receipt rather than repeated
with a new operation key.
