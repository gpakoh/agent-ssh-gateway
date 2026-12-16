"""Tests for the mcp-token CLI tool."""

import json

import pytest

from examples.mcp_server.token_store import TokenStore
from scripts.mcp_token_cli import main


@pytest.fixture
def store_path(tmp_path, monkeypatch):
    path = str(tmp_path / "tokens.json")
    monkeypatch.setenv("MCP_TOKEN_STORE_FILE", path)
    return path


def test_cli_create_output_text(store_path):
    exit_code = main(["create", "my-token"])
    assert exit_code == 0

    store = TokenStore(store_path)
    entries = store.load()
    assert len(entries) == 1
    assert entries[0].name == "my-token"
    assert entries[0].profile == "full"
    assert entries[0].token_hash.startswith("sha256:")
    assert entries[0].expires_at is None


def test_cli_create_with_profile(store_path):
    exit_code = main(["create", "operator-token", "--profile", "operator"])
    assert exit_code == 0

    store = TokenStore(store_path)
    entries = store.load()
    assert len(entries) == 1
    assert entries[0].name == "operator-token"
    assert entries[0].profile == "operator"


def test_cli_create_with_typo_profile_raises_instead_of_creating_token(store_path):
    """P0 audit finding: a typo'd --profile (e.g. "operatr") must not
    silently create a token with some other profile's scopes. In
    practice argparse's `choices=` already rejects it before
    get_profile_scopes() is ever reached (SystemExit(2)) -- this pins
    that behavior so it can't regress (e.g. choices= being dropped) back
    to get_profile_scopes()'s old silent fallback-to-operator. Either
    way, no token may end up written to the store."""
    with pytest.raises(SystemExit) as exc_info:
        main(["create", "typo-token", "--profile", "operatr"])
    assert exc_info.value.code == 2

    store = TokenStore(store_path)
    assert store.load() == []


def test_cli_create_output_json(store_path, capsys):
    exit_code = main(["create", "json-token", "--output", "json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["name"] == "json-token"
    assert data["token"].startswith("mcp_")
    assert data["token_hash"].startswith("sha256:")
    assert len(data["scopes"]) > 0


def test_cli_list_empty(store_path, capsys):
    exit_code = main(["list"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "No tokens" in captured.out


def test_cli_list_with_tokens(store_path, capsys):
    main(["create", "tok-a"])
    main(["create", "tok-b", "--profile", "operator"])
    captured = capsys.readouterr()
    # list command
    main(["list"])
    captured = capsys.readouterr()
    assert "tok-a" in captured.out
    assert "tok-b" in captured.out
    assert "operator" in captured.out


def test_cli_list_json(store_path, capsys):
    main(["create", "json-list"])
    _ = capsys.readouterr()
    main(["list", "--output", "json"])
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert len(data) == 1
    assert data[0]["name"] == "json-list"


def test_cli_revoke(store_path):
    main(["create", "revocable"])
    store = TokenStore(store_path)
    entry = store.load()[0]
    exit_code = main(["revoke", entry.id])
    assert exit_code == 0

    store2 = TokenStore(store_path)
    assert store2.load()[0].revoked_at is not None


def test_cli_revoke_nonexistent(store_path, capsys):
    exit_code = main(["revoke", "nonexistent"])
    assert exit_code != 0
    captured = capsys.readouterr()
    assert "not found" in captured.err.lower()


def test_cli_rotate(store_path):
    main(["create", "rotatable"])
    store = TokenStore(store_path)
    old_entry = store.load()[0]
    old_hash = old_entry.token_hash
    old_id = old_entry.id

    exit_code = main(["rotate", old_id])
    assert exit_code == 0

    store2 = TokenStore(store_path)
    entries = store2.load()
    assert len(entries) == 2
    # old should be revoked
    old = [e for e in entries if e.id == old_id][0]
    assert old.revoked_at is not None
    # new should be active with different hash
    new = [e for e in entries if e.id != old_id][0]
    assert new.token_hash != old_hash
    assert new.revoked_at is None


def test_mail_cli_explicit_profile_secret_file_and_expiry(store_path, tmp_path, capsys):
    import stat
    import time

    from examples.mcp_server.oauth_provider import hash_token
    from examples.mcp_server.token_store import _parse_expiry_epoch
    from examples.mcp_server.tool_scopes import ACCESS_PROFILES, MAIL_TOKEN_PREFIX

    destination = tmp_path / "mail-credential"
    before = time.time()
    assert main(["create", "mail-pilot", "--profile", "mail-agent",
                 "--token-file", str(destination), "--output", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    raw = destination.read_text().strip()
    entry, = TokenStore(store_path).load()
    assert raw.startswith(MAIL_TOKEN_PREFIX)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert raw not in json.dumps(data)
    assert "token" not in data and "token_hash" not in data
    assert entry.token_hash == hash_token(raw)
    assert entry.profile == "mail-agent" and entry.client_id == "mcp_static"
    assert entry.scopes == ["mcp:mail:read", "mcp:mail:send"]
    expiry = _parse_expiry_epoch(entry.expires_at)
    assert before + 86398 <= expiry <= time.time() + 86400
    assert "mail-agent" not in ACCESS_PROFILES
    assert all(not scope.startswith("mcp:mail:") for scopes in ACCESS_PROFILES.values() for scope in scopes)

    # Mail rotation changes the project grant identity. Do not silently
    # issue a replacement via the general CLI rotation path.
    assert main(["rotate", entry.id]) == 1
    assert len(TokenStore(store_path).load()) == 1
    assert main(["revoke", entry.id]) == 0
    assert TokenStore(store_path).load()[0].revoked_at is not None


def test_mail_cli_never_uses_default_profile_or_overwrites_secret(store_path, tmp_path, monkeypatch):
    destination = tmp_path / "existing"
    destination.write_text("preserve")
    monkeypatch.setenv("MCP_PUBLIC_TOKEN_PROFILE", "mail-agent")
    assert main(["create", "implicit"]) == 1
    assert main(["create", "mail", "--profile", "mail-agent"]) == 1
    assert main(["create", "mail", "--profile", "mail-agent",
                 "--token-file", str(destination)]) == 1
    assert destination.read_text() == "preserve"
    assert TokenStore(store_path).load() == []


@pytest.mark.asyncio
async def test_cli_mail_token_admitted_by_existing_provider(store_path, tmp_path, capsys):
    from examples.mcp_server.mail_identity import validate_mail_access
    from examples.mcp_server.oauth_provider import GatewayOAuthProvider

    destination = tmp_path / "mail-credential"
    assert main(["create", "mail", "--profile", "mail-agent",
                 "--token-file", str(destination)]) == 0
    assert destination.read_text().strip() not in capsys.readouterr().out
    store = TokenStore(store_path)
    provider = GatewayOAuthProvider()
    provider.set_token_store(store)
    assert provider.load_tokens() == 1
    access = await provider.load_access_token(destination.read_text().strip())
    principal = await validate_mail_access(access, store, required={"mcp:mail:read"})
    assert principal.startswith("mail-v1:")


def test_cli_rotate_json(store_path, capsys):
    main(["create", "rot-json"])
    _ = capsys.readouterr()
    store = TokenStore(store_path)
    old_id = store.load()[0].id

    exit_code = main(["rotate", old_id, "--output", "json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["token"].startswith("mcp_")
    assert data["token_hash"].startswith("sha256:")
