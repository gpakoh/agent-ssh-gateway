# Deployment Overlays

How the gateway compose system separates public generic config from live private config.

## Architecture

```
docker/docker-compose.yml          ← tracked, generic, public
docker/docker-compose.live.yml     ← gitignored, live-specific, private
docker/docker-compose.notifier.yml ← tracked, opt-in overlay
docker/.env                        ← gitignored, live secrets + paths
docker/.env.example                ← tracked, placeholder template
```

## What Goes Where

### Tracked (public repo)

| File | Purpose |
|------|---------|
| `docker/docker-compose.yml` | Generic compose: services, health checks, security hardening. Uses env var placeholders for host-specific values. |
| `docker/docker-compose.notifier.yml` | Optional notifier sidecar overlay. Dry-run by default. |
| `docker/.env.example` | Template showing required env vars with placeholder values. |
| `docker/docker-compose.live.example.yml` | Template showing live overlay structure (no real IPs/paths). |

### Gitignored (private, local only)

| File | Purpose |
|------|---------|
| `docker/docker-compose.live.yml` | Live overlay: macvlan network, real workspace mount, static IP. |
| `docker/.env` | Live secrets (API_KEY, JWT_SECRET, etc.) + workspace paths. |

## Deploy Commands

### Generic (no live overlay)

```bash
docker compose -f docker/docker-compose.yml up -d --build
```

### With live overlay (real deployment)

```bash
docker compose -f docker/docker-compose.yml -f docker/docker-compose.live.yml up -d --build
```

### With notifier overlay

```bash
docker compose -f docker/docker-compose.yml -f docker/docker-compose.notifier.yml up -d
```

## Preflight Check

```bash
python3 scripts/compose_live_preflight.py
```

Verifies:
- `docker/docker-compose.live.yml` exists locally and is gitignored
- `docker/.env` exists locally and is gitignored
- Main compose is generic (no hardcoded host IPs/paths)
- Rendered compose has readonly mounts where expected

## Live MCP OAuth Notes

- `mcp-oauth` must use an internal Gitea API base, not the host loopback URL.
- Set `GITEA_API_BASE=http://gitea:3000/api/v1` in `docker/.env` for the
  compose deployment shown in `docker/docker-compose.yml`.
- Do not point `GITEA_API_BASE` at `http://127.0.0.1:3005/...` inside the
  `mcp-oauth` container: container loopback is not the host's Gitea listener and
  live `gitea_*` MCP tools will fail with remote-unavailable errors.
- Keep `GITEA_FORWARDED_HOST` / `GITEA_FORWARDED_PROTO` aligned with the public Gitea
  origin when the client is expected to emit public-facing PR URLs.
- If registered project Git remotes use an additional internal Gitea hostname or IP,
  set `GITEA_TRUSTED_REMOTE_HOSTS` to a comma/space-separated allowlist of those hosts.
  The control plane uses this only to recognize the repository identity; authenticated
  fetches are re-resolved through the Gitea API and do not reuse checkout credentials.

## Private Streamable HTTP network authentication

The private `mcp-server` transport retains its required bearer credential by
default. A reviewed isolated network may optionally authorize exact direct
clients without a bearer header. Configure **both** variables in the
operator-owned `docker/.env` (never in tracked source):

```dotenv
MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS=
MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP=
MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS=
```

Supply a comma-separated list of exact RFC1918 IPv4 client addresses, the exact
private IP assigned to the MCP container, and any exact browser-extension
origin needed by the client. No CIDRs, wildcards, public IPs, or loopback
addresses are accepted for network authentication. Requests must arrive on
that destination and use its IP:port Host value. An explicit invalid bearer
header, a forwarded-header request, or a request from another source still
requires bearer authentication; Origin validation remains enabled. Uvicorn
proxy-header processing is disabled when the feature is configured.

This is network-based access, not device or user identity. Before enabling,
enforce anti-spoofing and restrict access to the private MCP endpoint in the
hypervisor/network firewall. Do not route or publish it externally. Keep the
existing bearer credential and `mcp_client_safe` profile. The bearer client
may retain `mcp_client_write`; trusted clients use a separate catalog and
session manager. The default trusted profile is inspection-only. Public OAuth
and SSE are unaffected.

The generic Compose file does not create or attach a private macvlan.
Assign the static IP through an operator-managed deployment overlay that is
also used during every redeploy and rollback. A manual `docker network connect`
does not persist across container replacement. Verify the default route
remains on the original internal network. A smoke check from the trusted VM
must complete MCP initialize and tools/list; from another VM the same
unauthenticated request must still return 401. Clear all three network settings and
recreate the private transport to revert to bearer-only access.

## Optional private MCP macvlan

The registry deploy script selects a fixed private MCP overlay based on the
operator's profile. In the operator-owned `docker/.env`, configure all three settings:

```dotenv
MCP_STREAMABLE_HTTP_MACVLAN_NETWORK=<existing-private-macvlan-name>
MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP=<reserved-private-mcp-ipv4>
MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS=<exact-client-ipv4>
```

The existing external network is reused; no Docker network is created.
With all three settings absent the base stack is unchanged. The loopback
bearer server retains its existing configuration and privileges. Set
`MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE` to choose the tool surface:

- `readonly` (default): the original `compose.private-mcp.example.yml` overlay
  attaches the bearer server, with an explicit inspection allowlist.
- `developer`: `compose.private-mcp-shared.example.yml` attaches the existing
  OAuth executor instead; the private registry is limited to the project,
  Git, tests, PR/CI and coordination allowlist and corresponding scopes.
- `full`: the same shared executor with the existing full scope bundle and
  registered tool catalog. This grants real project, repository and
  infrastructure access, not merely visibility. Tool policies, leases,
  audit and confirmation requirements remain in force.

Elevated registry deployments serve the same private IP and port 8087
directly in `mcp-oauth`, with a separate SDK session manager and a
private-provider-only ephemeral credential inserted after the direct-peer
gate. The public OAuth provider does not recognize this credential. No
OAuth token, key, workspace mount, candidate store or executor is copied
into the bearer container. The private listener binds only the selected
address and has no public port mapping. The existing bearer service remains
on its loopback-published port. During migration, release the old attachment
before attaching the new owner; rollback restores the observed topology
on the selected network. If the operator requests a privilege reduction
from the shared listener, rollback does not restore elevated private access.

Both elevated profiles require `mcp_client_write`, exactly one trusted client,
one exact Chromium extension Origin in `MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS`,
and `MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED=true`. The latter is an
operator assertion, not a measured network security property. Set it only after
verifying anti-spoofing and endpoint access restrictions on the actual network,
including other hosts and containers sharing the layer-2 segment. The elevated
transport refuses requests without the exact extension Origin. Origin and IP
are not cryptographic device authentication; a malicious process on a trusted
machine can forge the Origin. Prefer bearer authentication for privileged
access if isolation or client integrity cannot be established. Incomplete or
invalid elevated configuration is rejected before container replacement.
The private shared listener rejects other peers, forwarded headers, incoming
Authorization headers, and all non-MCP routes. Public OAuth remains unchanged.

For elevated profiles, preflight also requires an internal macvlan without
a gateway, reserved client IPs in Docker IPAM, and no attached endpoint other
than the exact old/new MCP owner. Before enabling, verify the host/switch or
hypervisor enforces client IP/MAC anti-spoofing and restricts access to this
endpoint. Docker preflight does not prove offline-host absence or device
identity. Deploy smoke checks the actual private socket denies the local
non-client, and checks real workspace/SSH inventories and configured Gitea
authentication through the existing executor. Final client acceptance still
requires real calls from the trusted client.
After rollout verify both interfaces, the default route, a real MCP initialize
from the designated client, rejection from another client, and the bearer and
OAuth smoke tests. For a browser Origin, allow only its exact trusted extension
origin in `MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS`, if required.

## Adding a New Private Value

1. Add placeholder to `docker/.env.example` with descriptive comment
2. Add env var reference to `docker/docker-compose.yml` using `${VAR:-default}` syntax
3. Set real value in `docker/.env` (gitignored)
4. Run `python3 scripts/compose_live_preflight.py` to verify

For required secrets referenced via `${VAR:?message}` in compose, deploys will fail at
compose-interpolation time if the key is absent from `docker/.env`.

## Common Mistakes

| Mistake | Why it's bad | Fix |
|---------|-------------|-----|
| Putting real IPs in `docker-compose.yml` | Leaks infra to public repo | Move to `.env` + overlay |
| Committing `docker/.env` | Secrets in git history | Add to `.gitignore`, rotate secrets |
| Committing `docker-compose.live.yml` | Leaks network topology | Add to `.gitignore` |
| Using `docker compose -e` | Not supported, silent failure | Use `.env` file or env vars |

## Compose access to root-owned deployment secrets

The admin OAuth service can set `MCP_COMPOSE_RUNNER_IMAGE` to an exact
`repository@sha256:digest` MCP server image. Registry deployment passes the same
verified MCP image digest to this setting, including rollback.

For an explicit allowed project directory, Compose then runs in a short-lived
helper as UID 0 with no capabilities, no network, a read-only root filesystem,
a bounded tmpfs and only that project directory mounted read-only at its host
path plus the existing Docker socket. This allows Compose to read a root-owned
0600 `.env` without changing ownership or permissions or returning its contents.
The daemon still creates service volumes at their original host paths.

Existing admin scope checks, pending-action confirmation, service binding,
operation receipts and output redaction still apply. No helper is used for an
implicit project directory or when the setting is empty. Mutable image tags are
rejected. Compose builds that need sources outside the selected project need a
separately prepared image; the helper does not mount a parent workspace.

For private registries, the production deploy job owns an operator Docker
config volume named `mcp-compose-registry-auth`. After its normal registry
login, CI resolves the exact just-published MCP image to a registry digest,
uses that immutable image only as a Docker CLI helper, and rotates the volume
with `docker login --password-stdin` from the shared
`infra-quart/secrets/registry.token` file (mounted read-only into the deploy
job). The deploy job exports only
`MCP_COMPOSE_DOCKER_CONFIG_VOLUME=mcp-compose-registry-auth` to Compose, so the
recreated `mcp-oauth` receives the non-secret selector while the registry token
never becomes an MCP tool argument, Compose variable, tracked file, or
container environment value.

The pinned Compose helper later mounts that volume read-only at
`/run/mcp-docker-config` and sets `DOCKER_CONFIG` to that directory. The volume
must contain Docker client `config.json`; it is deliberately not mounted into
`mcp-oauth` itself, only into the short-lived pinned Compose helper when a
validated project directory is used.

For a manual/non-CI deployment, provision or rotate the same operator-owned
volume outside ChatGPT/MCP using an approved digest-pinned Docker CLI image and
`docker login --password-stdin`, reading the token from the shared
`infra-quart/secrets/registry.token` file, then set the selector in the private
`docker/.env`, for example:

```bash
docker volume create mcp-compose-registry-auth
printf '%s' "$REGISTRY_TOKEN" | docker run --rm -i \
  --user 0:0 \
  -e DOCKER_CONFIG=/docker-config \
  -v mcp-compose-registry-auth:/docker-config \
  --entrypoint /usr/bin/docker "$MCP_COMPOSE_RUNNER_IMAGE" \
  login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
```

Then set `MCP_COMPOSE_DOCKER_CONFIG_VOLUME=mcp-compose-registry-auth` in
`docker/.env` and recreate `mcp-oauth`.

Candidate preparation scans only deterministic ids that can belong to the
requested project and branch. Missing or unsafe metadata in that lineage still
fails closed with `CANDIDATE_LINEAGE_SCAN_FAILED`, the candidate id and a repair
action; unrelated abandoned clones no longer block all registered projects.
