"""Publish retirement requests on the shared filesystem for workers to consume."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


def _validate_directory(path: Path) -> None:
    metadata = path.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & 0o022
    ):
        raise PermissionError(f"{path} must be a service-owned directory with no group or other write access")


def load_requests(directory: Path) -> dict[str, str]:
    """Return outstanding requests keyed by session ID, with the owner as the value."""
    if not directory.exists() and not directory.is_symlink():
        return {}
    _validate_directory(directory.parent)
    _validate_directory(directory)
    return {
        path.name: path.read_text().strip()
        for path in directory.iterdir()
        if _SESSION_ID.fullmatch(path.name) and stat.S_ISREG(path.lstat().st_mode)
    }


def request_retirement(directory: Path, session_id: str, owner: str) -> None:
    """Publish a request atomically. The per-session worker handles shutdown locally."""
    if not _SESSION_ID.fullmatch(session_id):
        raise ValueError(f"invalid Skaha session ID: {session_id!r}")
    _validate_directory(directory.parent)
    try:
        directory.mkdir(mode=0o755)
    except FileExistsError:
        pass
    else:
        # Workers run as submitters and must be able to traverse this directory.
        directory.chmod(0o755)
    _validate_directory(directory)
    with NamedTemporaryFile(mode="w", dir=directory, prefix=".request-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(owner + "\n")
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            temporary.replace(directory / session_id)
        finally:
            temporary.unlink(missing_ok=True)
