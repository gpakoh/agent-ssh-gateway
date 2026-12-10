"""Recovery of interrupted primary verifier syncs under the inherited FD 9.

Only the fixed generated .venv below the already admitted private verifier
root is eligible. Never remove the lock inode or source, and never replay a
check. An interrupted removal retains its admitted directory identity.
"""

from __future__ import annotations

import shlex

_SYNC_SOURCE = r"""
import fcntl
import os
import re
import shutil
import stat
import sys
from pathlib import Path

project_root = Path(sys.argv[1])
action = sys.argv[2]
root = Path(sys.argv[3]) if len(sys.argv) == 4 else project_root
marker = root / ".sync-incomplete-v1"
venv = root / ".venv"

def info(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None

def owned_directory(path, device=None, private=False):
    value = path.lstat()
    if not stat.S_ISDIR(value.st_mode):
        raise ValueError("unsafe directory type")
    if value.st_uid != os.geteuid():
        raise ValueError("unsafe directory owner")
    if device is not None and value.st_dev != device:
        raise ValueError("unsafe directory device")
    if private and value.st_mode & 0o077:
        raise ValueError("unsafe directory permissions")
    return value

def identity(value):
    return (value.st_dev, value.st_ino)

def lock_identity(value, device):
    if (not stat.S_ISREG(value.st_mode) or value.st_uid != os.geteuid()
            or value.st_dev != device or value.st_nlink != 1):
        raise ValueError("unsafe lock")
    return identity(value)

def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def require_no_mounts(path):
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        for line in stream:
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
            if mount == path or path in mount.parents:
                raise ValueError("unexpected mount")

def generated(value, device):
    cfg = (venv / "pyvenv.cfg").lstat()
    if (not stat.S_ISREG(cfg.st_mode) or cfg.st_uid != os.geteuid()
            or cfg.st_dev != device or cfg.st_nlink != 1):
        raise ValueError("unrecognized environment")
    return value

def validate_tree(device):
    pending = [venv]
    count = 0
    linked = False
    while pending:
        directory = pending.pop()
        owned_directory(directory, device)
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > 200000:
                    raise ValueError("environment inventory exceeded")
                value = entry.stat(follow_symlinks=False)
                if value.st_dev != device or value.st_uid != os.geteuid():
                    raise ValueError("foreign environment entry")
                if stat.S_ISDIR(value.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(value.st_mode):
                    linked = linked or value.st_nlink != 1
                elif not stat.S_ISLNK(value.st_mode):
                    raise ValueError("special environment entry")
    return linked

def run():
    if not project_root.is_absolute() or project_root.resolve(strict=True) != project_root:
        raise ValueError("unsafe root")
    base = owned_directory(project_root.parent, private=True)
    # Both primary and user-specific fallback writers hold the original
    # per-project lock. No independent fallback lock or caller path.
    device = owned_directory(project_root, base.st_dev).st_dev
    if root != project_root:
        if (root.parent != project_root or root.resolve(strict=True) != root
                or not re.fullmatch(r"fallback-u%d-[A-Za-z0-9_.-]+" % os.geteuid(), root.name)):
            raise ValueError("unsafe root")
        owned_directory(root, device)
    lock = project_root / ".sync.lock"
    expected = lock_identity(os.fstat(9), device)
    if expected != lock_identity(lock.lstat(), device):
        raise ValueError("lock identity changed")
    # The same inherited open-file description remains locked until the
    # final writer exits. Never unlock or close the caller's lock.
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require_no_mounts(project_root)
    previous = info(marker)
    lease = None
    if previous is not None:
        owned_directory(marker, device, private=True)
        with os.scandir(marker) as entries:
            for entry in entries:
                if lease is not None or not re.fullmatch(r"[0-9]+-[0-9]+", entry.name):
                    raise ValueError("unknown sync marker")
                lease = marker / entry.name
                owned_directory(lease, device, private=True)
                if next(lease.iterdir(), None) is not None:
                    raise ValueError("unknown reclaim lease")
    current = info(venv)
    if current is not None:
        current = owned_directory(venv, device)
    if action == "probe":
        if previous is not None or current is None:
            print("sync")
            return
        generated(current, device)
        linked = validate_tree(device)
        if identity(venv.lstat()) != identity(current):
            raise ValueError("environment replaced")
        print("sync" if linked else "reuse")
        return
    if action == "finish":
        if previous is None or lease is not None or current is None:
            raise ValueError("uncommitted environment")
        generated(current, device)
        if validate_tree(device):
            raise ValueError("hardlinked environment after copy install")
        if identity(venv.lstat()) != identity(current):
            raise ValueError("environment replaced")
        marker.rmdir()
        sync_dir(root)
        return
    if action not in {"begin", "begin_rebuild"}:
        raise ValueError("unknown sync action")
    if previous is None:
        migrate = False
        if current is not None:
            generated(current, device)
            # Do not trust a stale isolation stamp after a rollback or a
            # check that introduced an alias. Observe the actual generated
            # tree under the existing lock before uv can change its files.
            migrate = validate_tree(device) or action == "begin_rebuild"
            if identity(venv.lstat()) != identity(current):
                raise ValueError("environment replaced")
        marker.mkdir(mode=0o700)
        sync_dir(root)
        if not migrate:
            return
    # Recovery or copy migration uses the same durable removal lease.
    if current is not None:
        if not getattr(shutil.rmtree, "avoids_symlink_attacks", False):
            raise ValueError("safe removal unavailable")
        name = "%d-%d" % identity(current)
        if lease is None:
            generated(current, device)
            lease = marker / name
            lease.mkdir(mode=0o700)
            sync_dir(marker)
        elif lease.name != name:
            raise ValueError("environment identity changed")
        validate_tree(device)
        if identity(venv.lstat()) != identity(current):
            raise ValueError("environment replaced")
        shutil.rmtree(venv)
        sync_dir(root)
        print("VERIFIER_SYNC_RECOVERED: interrupted environment removed", file=sys.stderr)
    if lease is not None:
        lease.rmdir()
        sync_dir(marker)

try:
    run()
except (OSError, ValueError, IndexError) as exc:
    # Fixed internal reasons or numeric errno only: do not print paths.
    reason = ("errno=%s" % exc.errno if isinstance(exc, OSError)
              else str(exc) if str(exc) in {
                  "unsafe root", "unsafe directory type", "unsafe directory owner",
                  "unsafe directory device", "unsafe directory permissions",
                  "unsafe lock", "lock identity changed",
                  "unexpected mount", "unrecognized environment", "unknown sync marker",
                  "unknown reclaim lease", "uncommitted environment", "unknown sync action",
                  "safe removal unavailable", "environment identity changed",
                  "environment inventory exceeded", "foreign environment entry",
                  "special environment entry", "environment replaced",
                  "hardlinked environment after copy install"
              } else "invalid state")
    print("VERIFIER_BOOTSTRAP_FAILED: unsafe or unavailable sync recovery (" + reason + ")", file=sys.stderr)
    raise SystemExit(90)
"""


def sync_transaction_command(action: str, *, fallback: bool = False) -> str:
    """Render fixed journal actions under the same per-project writer lease."""
    if action not in ({"begin", "begin_rebuild", "finish", "probe"} if fallback else {"begin", "finish"}):
        raise ValueError("unknown verifier sync action")
    command = f'verifier_uv python3 -I -c {shlex.quote(_SYNC_SOURCE)} "$PPROJ" {action}'
    return command + ' "$TMP_ROOT"' if fallback else command
