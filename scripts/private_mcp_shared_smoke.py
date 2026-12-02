"""Post-deploy private listener and shared executor readiness.

The local process is NOT the trusted Windows peer. Require a real denial on
the private socket, then prove project inventory and SSH-target inventory
through the existing authenticated OAuth endpoint. Do not impersonate the
private peer. Gitea authentication is checked by its existing read adapter
when configured. No credentials or response bodies are printed.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from examples.mcp_client_remote.fleet.gitea_client import GiteaClient  # noqa: E402


def _rpc(
    client: httpx.Client, headers: dict[str, str], body: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    with client.stream("POST", "/mcp", headers=headers, json=body) as response:
        if response.status_code == 202 and "id" not in body:
            return {}, ""
        if response.status_code != 200:
            raise RuntimeError("OAuth MCP request rejected")
        sid = response.headers.get("mcp-session-id", "")
        for line in response.iter_lines():
            if line.startswith("data:"):
                payload = json.loads(line[5:])
                break
        else:
            raise RuntimeError("OAuth MCP response missing")
        if payload.get("id") != body.get("id") or "error" in payload:
            raise RuntimeError("OAuth MCP protocol error")
        return payload, sid


def _inventory(client: httpx.Client, headers: dict[str, str], name: str, args: dict) -> dict:
    response, _ = _rpc(client, headers, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    result = response.get("result", {})
    envelope = result.get("structuredContent", {})
    if result.get("isError") or envelope.get("ok") is not True:
        raise RuntimeError("OAuth MCP inventory failed")
    inventory = envelope.get("result", {})
    count = inventory.get("count")
    if type(count) is not int or count < 0:
        raise RuntimeError("OAuth MCP inventory count invalid")
    return inventory


async def _check_gitea(token: str) -> None:
    async with GiteaClient(token) as client:
        user = await client.get_user()
        if not isinstance(user.get("login"), str) or not user["login"]:
            raise RuntimeError("Gitea identity unavailable")


def main() -> int:
    try:
        private_ip = os.environ["MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP"]
        token = os.environ["MCP_HEALTHCHECK_BEARER_TOKEN"]
        if not token:
            raise RuntimeError("missing health credential")
        with httpx.Client(trust_env=False, timeout=10.0) as client:
            response = client.get(f"http://{private_ip}:8087/mcp")
            if response.status_code != 401:
                raise RuntimeError("private listener failed local denial probe")
        port = int(os.environ.get("MCP_PORT", "8788"))
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        }
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15.0,
        ) as client:
            response, sid = _rpc(client, headers, {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "private-shared-smoke", "version": "1"},
                },
            })
            if not sid or "result" not in response:
                raise RuntimeError("OAuth MCP initialization failed")
            headers["Mcp-Session-Id"] = sid
            headers["Mcp-Protocol-Version"] = "2025-06-18"
            try:
                _rpc(client, headers, {"jsonrpc": "2.0", "method": "notifications/initialized"})
                registry = _inventory(client, headers, "project_list", {"limit": 10, "compact": True})
                projects = registry["count"]
                if not any(
                    isinstance(row.get("root"), str) and row["root"] and row.get("type") != "coordination-only"
                    for row in registry.get("projects", [])
                ):
                    raise RuntimeError("shared project registry has no workspace")
                targets = _inventory(client, headers, "list_ssh_targets", {})["count"]
                if os.environ.get("MCP_SSH_TARGETS_FILE") and targets < 1:
                    raise RuntimeError("configured SSH targets are unavailable")
            finally:
                client.delete("/mcp", headers=headers)
        gitea_token = os.environ.get("GITEA_TOKEN", "")
        if gitea_token:
            asyncio.run(_check_gitea(gitea_token))
        print(f"shared executor: projects={projects} ssh_targets={targets}; private local denial OK")
        print("Gitea authentication: " + ("OK" if gitea_token else "not configured"))
        return 0
    except Exception:
        print("private MCP shared executor smoke: failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
