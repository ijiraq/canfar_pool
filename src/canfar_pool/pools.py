"""Discover and record canfar-pool directories.

Each successful ``start`` / ``restart`` writes a small JSON stamp under the
shared install (``PREFIX/var/pools/``).  ``canfar-pool list`` reads those
stamps and, with ``--scan``, also looks for ``etc/pool.json`` under common
``/arc/home/*/canfar-pool*`` paths so pools created before the registry
existed still show up.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import socket
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .layout import PoolLayout, Settings, default_pool_dir
from .release import install_prefix

__all__ = [
    "PoolRecord",
    "describe",
    "list_pools",
    "mark_stopped",
    "register",
    "registry_dir",
]

_LOG = logging.getLogger(__name__)


def _prefix_from_release_env() -> Path | None:
    """Infer the shared install root from ``CANFAR_POOL_RELEASE``."""
    release = os.environ.get("CANFAR_POOL_RELEASE")
    if not release:
        return None
    path = Path(release).resolve()
    # Published: PREFIX/releases/<ver>
    for candidate in (path.parent.parent, path.parent, path):
        if (candidate / "condor").is_dir() or (candidate / "bin" / "canfar-pool").exists():
            return candidate
    return None


def registry_dir() -> Path:
    """Return the directory that holds pool stamp files."""
    env = os.environ.get("CANFAR_POOL_REGISTRY")
    if env:
        return Path(env)
    prefix = install_prefix() or _prefix_from_release_env()
    if prefix is not None:
        return prefix / "var" / "pools"
    # Developer checkout: keep stamps next to the package tree.
    from .layout import PACKAGE_ROOT

    return PACKAGE_ROOT / "var" / "pools"


def _stamp_name(user: str, pool4: str) -> str:
    safe_user = "".join(c if c.isalnum() or c in "-_" else "_" for c in user) or "user"
    return f"{safe_user}-{pool4}.json"


@dataclass
class PoolRecord:
    """One known pool directory."""

    path: str
    user: str
    pool4: str
    port: int = 9618
    default_image: str = ""
    images: dict[str, int] = field(default_factory=dict)
    head_addr: str | None = None
    state: str = "unknown"
    """``running_here``, ``running``, ``stopped``, ``unreachable``, or ``unknown``."""
    master_pid: int | None = None
    registered_at: float | None = None
    updated_at: float | None = None
    hostname: str = ""
    source: str = "registry"
    """``registry`` or ``scan``."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _write_stamp(record: PoolRecord) -> Path:
    directory = registry_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _stamp_name(record.user, record.pool4)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record.to_dict(), indent=2) + "\n")
    tmp.replace(path)
    try:
        path.chmod(0o644)
        directory.chmod(0o755)
    except OSError:
        pass
    return path


def register(layout: PoolLayout, settings: Settings | None = None, *, state: str = "running") -> PoolRecord:
    """Write or update the registry stamp for ``layout``."""
    settings = settings or layout.load_settings()
    addr = layout.read_head_addr()
    now = time.time()
    existing = _read_stamp(layout)
    record = PoolRecord(
        path=str(layout.root.resolve()),
        user=settings.user,
        pool4=layout.pool4,
        port=settings.port,
        default_image=settings.default_image,
        images=dict(settings.images),
        head_addr=f"{addr[0]}:{addr[1]}" if addr else None,
        state=state,
        master_pid=None,
        registered_at=existing.registered_at if existing and existing.registered_at else now,
        updated_at=now,
        hostname=socket.gethostname(),
        source="registry",
    )
    try:
        from . import head

        record.master_pid = head.master_pid(layout, settings)
        if record.master_pid is not None:
            record.state = "running_here"
    except Exception:  # noqa: BLE001
        pass
    _write_stamp(record)
    return record


def mark_stopped(layout: PoolLayout, settings: Settings | None = None) -> PoolRecord | None:
    """Update the stamp after a deliberate ``stop`` in this session."""
    if not layout.settings_file.exists():
        return None
    settings = settings or layout.load_settings()
    record = register(layout, settings, state="stopped")
    record.master_pid = None
    record.state = "stopped"
    record.updated_at = time.time()
    _write_stamp(record)
    return record


def _read_stamp(layout: PoolLayout) -> PoolRecord | None:
    settings = layout.load_settings() if layout.settings_file.exists() else Settings()
    path = registry_dir() / _stamp_name(settings.user if layout.settings_file.exists() else getpass.getuser(), layout.pool4)
    # Also try any stamp that points at this path.
    for stamp in _iter_stamps():
        if Path(stamp.path).resolve() == layout.root.resolve():
            return stamp
    if not path.exists():
        return None
    try:
        return PoolRecord(**{k: v for k, v in json.loads(path.read_text()).items() if k in PoolRecord.__dataclass_fields__})
    except (OSError, ValueError, TypeError):
        return None


def _iter_stamps() -> list[PoolRecord]:
    directory = registry_dir()
    if not directory.is_dir():
        return []
    found: list[PoolRecord] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        known = {k: v for k, v in data.items() if k in PoolRecord.__dataclass_fields__}
        try:
            found.append(PoolRecord(**known))
        except TypeError:
            continue
    return found


def _scan_homes() -> list[Path]:
    """Return pool directories found under ``/arc/home/*/canfar-pool*``."""
    home_root = Path("/arc/home")
    if not home_root.is_dir():
        return []
    found: list[Path] = []
    try:
        users = list(home_root.iterdir())
    except OSError:
        return []
    for user_dir in users:
        if not user_dir.is_dir():
            continue
        try:
            for candidate in user_dir.glob("canfar-pool*"):
                if (candidate / "etc" / "pool.json").is_file():
                    found.append(candidate.resolve())
        except OSError:
            continue
    # Always include this user's default even if the glob missed it.
    default = default_pool_dir()
    if (default / "etc" / "pool.json").is_file():
        found.append(default.resolve())
    return sorted(set(found))


def _tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def describe(layout: PoolLayout, *, source: str = "registry") -> PoolRecord:
    """Build a live view of one pool directory."""
    from . import head

    if not layout.settings_file.exists():
        return PoolRecord(
            path=str(layout.root),
            user=getpass.getuser(),
            pool4=layout.pool4,
            state="unknown",
            source=source,
        )
    settings = layout.load_settings()
    addr = layout.read_head_addr()
    pid = head.master_pid(layout, settings)
    state = "stopped"
    if pid is not None:
        state = "running_here"
    elif addr is not None:
        state = "running" if _tcp_open(addr[0], addr[1]) else "unreachable"
    return PoolRecord(
        path=str(layout.root.resolve()),
        user=settings.user,
        pool4=layout.pool4,
        port=settings.port,
        default_image=settings.default_image,
        images=dict(settings.images),
        head_addr=f"{addr[0]}:{addr[1]}" if addr else None,
        state=state,
        master_pid=pid,
        hostname=socket.gethostname() if pid is not None else "",
        source=source,
        updated_at=time.time(),
    )


def list_pools(*, scan: bool = False, mine: bool = False) -> list[PoolRecord]:
    """Return known pools, freshest live state preferred.

    Parameters
    ----------
    scan : `bool`
        Also search ``/arc/home/*/canfar-pool*``.
    mine : `bool`
        Only pools whose ``user`` is the current login name.
    """
    me = getpass.getuser()
    by_path: dict[str, PoolRecord] = {}

    for stamp in _iter_stamps():
        root = Path(stamp.path)
        if (root / "etc" / "pool.json").is_file():
            by_path[str(root.resolve())] = describe(PoolLayout(root), source="registry")
        else:
            stamp.state = "missing"
            by_path[stamp.path] = stamp

    if scan:
        for root in _scan_homes():
            key = str(root)
            if key not in by_path:
                by_path[key] = describe(PoolLayout(root), source="scan")

    records = list(by_path.values())
    if mine:
        records = [r for r in records if r.user == me]
    records.sort(key=lambda r: (r.user, r.path))
    return records
