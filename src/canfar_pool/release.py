"""Locate the shared canfar-pool install and the matching HTCondor build.

A published tree looks like::

    PREFIX/
      bin/canfar-pool
      current -> releases/<version>
      releases/<version>/{python,venv,libexec,docs,...}
      condor/deb13/   # HTCondor for glibc >= 2.38
      condor/el8/     # HTCondor for older glibc
      condor/current -> deb13 or el8  (per-machine choice is made at runtime)

A pool records ``release_dir`` (the resolved ``releases/<version>`` path)
when it starts, so publishing a new ``current`` never changes code under a
running head.  Condor itself is selected each time a process starts, from
the host's glibc.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .layout import PACKAGE_ROOT

__all__ = [
    "condor_platform_dir",
    "glibc_version",
    "install_prefix",
    "pick_condor_root",
    "resolve_release_dir",
]

_GLIBC = re.compile(r"release version (\d+)\.(\d+)")


def glibc_version() -> tuple[int, int] | None:
    """Return the host's glibc ``(major, minor)``, or `None` if unknown."""
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6")
        libc.gnu_get_libc_version.restype = ctypes.c_char_p
        text = libc.gnu_get_libc_version().decode()
    except Exception:  # noqa: BLE001
        return None
    match = re.fullmatch(r"(\d+)\.(\d+)", text.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def install_prefix(release_dir: Path | None = None) -> Path | None:
    """Return the shared install root, if one can be found.

    Order: ``$CANFAR_POOL_PREFIX``, ``$CANFAR_POOL_RELEASE``'s install root,
    the recorded release's install root, then the package tree.
    """
    env = os.environ.get("CANFAR_POOL_PREFIX")
    if env:
        return Path(env).resolve()
    release = os.environ.get("CANFAR_POOL_RELEASE")
    if release:
        path = Path(release).resolve()
        for candidate in (path.parent.parent, path.parent, path):
            if (candidate / "condor").is_dir() or (candidate / "bin" / "canfar-pool").exists():
                return candidate
    if release_dir is not None:
        path = release_dir.resolve()
        if path.parent.name == "releases":
            candidate = path.parent.parent
            if (candidate / "condor").is_dir():
                return candidate
    if (PACKAGE_ROOT / "condor").is_dir():
        return PACKAGE_ROOT.resolve()
    # Published release tree copied under PREFIX/releases/<ver>.
    parent = PACKAGE_ROOT.parent
    if PACKAGE_ROOT.name != "canfar_pool" and (parent.parent / "condor").is_dir():
        return parent.parent.resolve()
    return None


def resolve_release_dir(recorded: str = "") -> Path:
    """Return the release directory a pool should pin.

    Prefer an already-recorded path; otherwise ``$CANFAR_POOL_RELEASE``;
    otherwise ``PREFIX/current`` when published; otherwise the checkout
    ``PACKAGE_ROOT``.
    """
    if recorded:
        path = Path(recorded)
        if path.is_dir():
            return path.resolve()
    env = os.environ.get("CANFAR_POOL_RELEASE")
    if env:
        return Path(env).resolve()
    prefix = install_prefix()
    if prefix is not None:
        current = prefix / "current"
        if current.is_dir():
            return current.resolve()
        if (prefix / "libexec").is_dir():
            return prefix.resolve()
    return PACKAGE_ROOT.resolve()


def condor_platform_dir(prefix: Path | None = None) -> Path:
    """Return ``PREFIX/condor/deb13`` or ``.../el8`` for this host's glibc."""
    prefix = prefix or install_prefix()
    if prefix is None:
        raise FileNotFoundError("no canfar-pool install prefix; set CANFAR_POOL_PREFIX")
    version = glibc_version()
    # Debian13 Condor needs glibc 2.38+.
    name = "deb13" if version is not None and version >= (2, 38) else "el8"
    path = prefix / "condor" / name
    if not (path / "sbin" / "condor_master").exists():
        other = prefix / "condor" / ("el8" if name == "deb13" else "deb13")
        if (other / "sbin" / "condor_master").exists():
            return other
        raise FileNotFoundError(f"HTCondor build not found under {prefix / 'condor'}")
    return path


def pick_condor_root(release_dir: Path) -> Path:
    """Return the HTCondor tree for this host.

    Looks under the install prefix that owns ``release_dir``, then under
    ``release_dir/condor/current`` (developer layout that downloaded a
    tarball into the pool or release).
    """
    # release_dir is PREFIX/releases/<ver> or the checkout root.
    candidates = []
    prefix = install_prefix(release_dir)
    if prefix is not None:
        try:
            candidates.append(condor_platform_dir(prefix))
        except FileNotFoundError:
            pass
        current = prefix / "condor" / "current"
        if current.exists():
            candidates.append(current.resolve())
    local = release_dir / "condor" / "current"
    if local.exists():
        candidates.append(local.resolve())
    # Checkout / pool-local unpack used during development.
    for path in candidates:
        if (path / "sbin" / "condor_master").exists():
            return path
    raise FileNotFoundError(
        "no HTCondor release found; publish with tools/build_release.sh "
        "or set CANFAR_POOL_PREFIX"
    )
