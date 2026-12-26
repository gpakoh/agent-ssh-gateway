"""Upload/download one coverage artifact via the GitHub Actions API.

The ``actions/upload-artifact`` / ``actions/download-artifact`` actions
cannot be used on the GitHub mirror: v3 is rejected by the hosted runner
at "Set up job" (deprecated), and v4 aborts on the Gitea runner pool
(GHES detection). This stdlib-only helper talks to the GitHub API with
``github.token`` instead, so the ``test`` and ``coverage`` jobs need no
``uses:`` step at all and work identically on both servers.

Upload:  POST /repos/{repo}/actions/artifacts  (multipart, one file)
Download: GET /repos/{repo}/actions/artifacts?name={name} then
          GET /repos/{repo}/actions/artifacts/{id}/zip (follow redirects,
          no credentials on the redirect target).

Usage:
    python3 scripts/ci_github_artifacts.py upload <name> <path>
    python3 scripts/ci_github_artifacts.py download <name> <dest-dir>

Environment: GITHUB_TOKEN (required), GITHUB_REPOSITORY, GITHUB_RUN_ID,
GITHUB_API_URL (default https://api.github.com).
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
MAX_ZIP_BYTES = 20 * 1024 * 1024


def _fail(message: str) -> None:
    print(f"::error::{message}", file=sys.stderr)
    raise SystemExit(1)


def _request(
    method: str,
    url: str,
    *,
    token: str | None,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    follow_redirects: bool = True,
    timeout: int = 60,
) -> urllib.response.addinfourl:
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler())
    try:
        return opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        _fail(f"GitHub API {method} {url} failed: HTTP {exc.code} {body}")
    except urllib.error.URLError as exc:
        _fail(f"GitHub API {method} {url} failed: {exc.reason}")
    except OSError as exc:
        _fail(f"GitHub API {method} {url} failed: {exc}")


def _api_url() -> str:
    return os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        _fail(f"{name} is required")
    return value


def _validate_name(name: str) -> None:
    if not NAME_RE.fullmatch(name):
        _fail("artifact name is invalid")


def upload(name: str, path: str) -> None:
    _validate_name(name)
    file = Path(path)
    if not file.is_file():
        _fail(f"artifact file not found: {path}")
    token = _env("GITHUB_TOKEN")
    repo = _env("GITHUB_REPOSITORY")
    run_id = _env("GITHUB_RUN_ID")
    boundary = f"----ci-artifacts-{uuid.uuid4().hex}"
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="name"\r\n\r\n',
            f"{name}\r\n".encode(),
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="files[0]"; filename="'
            + file.name.encode()
            + b'"\r\nContent-Type: application/octet-stream\r\n\r\n',
            file.read_bytes(),
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    url = (
        f"{_api_url()}/repos/{repo}/actions/artifacts"
        f"?upload_url=true&run_id={urllib.parse.quote(run_id)}"
    )
    with _request(
        "POST",
        url,
        token=token,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        data=body,
    ) as resp:
        payload = json.load(resp)
    if not payload.get("id"):
        _fail("GitHub artifact upload returned no artifact id")
    print(f"Uploaded artifact {name} (id {payload['id']})")


def download(name: str, dest_dir: str) -> None:
    _validate_name(name)
    token = _env("GITHUB_TOKEN")
    repo = _env("GITHUB_REPOSITORY")
    query = urllib.parse.urlencode({"name": name, "per_page": "100"})
    with _request(
        "GET",
        f"{_api_url()}/repos/{repo}/actions/artifacts?{query}",
        token=token,
    ) as resp:
        payload = json.load(resp)
    artifacts = payload.get("artifacts") or []
    if not artifacts:
        _fail(f"artifact not found: {name}")
    artifact_id = artifacts[0]["id"]
    with _request(
        "GET",
        f"{_api_url()}/repos/{repo}/actions/artifacts/{artifact_id}/zip",
        token=token,
        headers={"Accept": "application/zip"},
    ) as resp:
        data = resp.read(MAX_ZIP_BYTES + 1)
    if len(data) > MAX_ZIP_BYTES:
        _fail("artifact ZIP exceeds the size cap")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename.startswith("/") or ".." in Path(info.filename).parts:
                _fail(f"artifact ZIP contains unsafe member: {info.filename}")
            target = dest / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
    print(f"Downloaded artifact {name} (id {artifact_id}) into {dest_dir}")


def main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[1] not in ("upload", "download"):
        print(
            "usage: ci_github_artifacts.py upload <name> <path> | "
            "download <name> <dest-dir>",
            file=sys.stderr,
        )
        return 2
    if argv[1] == "upload":
        upload(argv[2], argv[3])
    else:
        download(argv[2], argv[3])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
