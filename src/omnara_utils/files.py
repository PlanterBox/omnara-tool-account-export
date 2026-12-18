"""Writing the export: private to the user, never overwriting, never outside the export directory."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePosixPath

ID_RE = re.compile(r"[A-Za-z0-9_-]+")


def make_dirs(path: Path) -> None:
    """Like mkdir -p, but every directory this creates is 0700."""
    if path.is_dir():
        return
    make_dirs(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)


def write_bytes(path: Path, data: bytes) -> None:
    """Write a new 0600 file. An existing file is an error: two resources never share a file."""
    make_dirs(path.parent)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(data)


def write_json(path: Path, value) -> None:
    write_bytes(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode())


def check_id(value) -> str:
    """A server-supplied ID, safe to use in a URL path and a file name."""
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError(f"malformed id from the API: {value!r}")
    return value


def dir_name(name, ident) -> str:
    """Readable and unique: the name is for people, the ID prevents collisions."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:60] or "unnamed"
    return f"{slug}__{check_id(ident)}"


def safe_target(root: Path, relative) -> Path:
    """Where a server-supplied relative path goes under `root`; ValueError if it would leave it."""
    if (
        not isinstance(relative, str)
        or not relative
        or "\0" in relative
        or "\\" in relative
        or PurePosixPath(relative).is_absolute()
        or any(part in ("", ".", "..") for part in relative.split("/"))
    ):
        raise ValueError(f"unsafe path from the API: {relative!r}")
    target = root / relative
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"path leaves the export directory: {relative!r}")
    return target
