"""Per-user Skaha registration dirs for the pool launcher.

Layout::

    var/registrations/          # 1770 sticky; skaha-users may create entries
      <user>/                   # owned by <user>; ACL ops user/group:rx
        cadcproxy.pem           # copy of the user's proxy (0600 + ACL ops:r)
        condor.idtoken          # minted by the ops-owned scheduler only

``canfar-pool register`` runs as the user and copies ``$HOME/.ssl/cadcproxy.pem``
into this tree so the ops-owned scheduler can read it (home PEMs stay
``0600`` and are never opened by the service).  The scheduler mints the
Condor IDTOKEN as ``<user>@canfar-shared`` only.

The sticky bit on the parent prevents another ``skaha-users`` member from
``mv``/``rm`` someone else's registration directory.

Ops ``canfar-pool init`` owns chmod/chgrp/ACL on the parent.  Users only
create ``registrations/$USER/``; they must not need to chmod the parent.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .auth import certificate_expiry

__all__ = [
    "CERTIFICATE_NAME",
    "CONDOR_TOKEN_NAME",
    "DEFAULT_OPS_GROUP",
    "DEFAULT_SUBMITTERS_GROUP",
    "RegisteredCredential",
    "TokenStore",
    "TokenStoreError",
    "apply_acl",
    "ensure_registrations_parent",
    "safe_user",
]

_LOG = logging.getLogger(__name__)

DEFAULT_OPS_GROUP = "canfar-pool-ops"
DEFAULT_SUBMITTERS_GROUP = "skaha-users"
CERTIFICATE_NAME = "cadcproxy.pem"
CONDOR_TOKEN_NAME = "condor.idtoken"

_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Linux posix_acl_{access,default} xattr payload (see acl(5)).
_ACL_USER_OBJ = 0x01
_ACL_USER = 0x02
_ACL_GROUP_OBJ = 0x04
_ACL_GROUP = 0x08
_ACL_MASK = 0x10
_ACL_OTHER = 0x20
_ACL_UNDEFINED_ID = 0xFFFFFFFF


class TokenStoreError(RuntimeError):
    """Token store path or payload is invalid."""


def safe_user(user: str) -> str:
    """Return ``user`` if it is a safe single path component."""
    if not user or not _USER_RE.fullmatch(user) or user in {".", ".."}:
        raise TokenStoreError(f"invalid user name for token store: {user!r}")
    return user


def _perm_bits(text: str) -> int:
    text = text.replace("-", "")
    bits = 0
    if "r" in text:
        bits |= 0o4
    if "w" in text:
        bits |= 0o2
    if "x" in text:
        bits |= 0o1
    return bits


def _resolve_uid(name: str) -> int | None:
    import pwd

    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        return None


def _resolve_gid(name: str) -> int | None:
    import grp

    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        return None


def _parse_acl_spec(spec: str) -> tuple[bool, int, int, int] | None:
    """Return ``(default, tag, perm, id)`` or None if the spec cannot be applied."""
    default = False
    body = spec
    if body.startswith("d:") or body.startswith("default:"):
        default = True
        body = body.split(":", 1)[1]
    parts = body.split(":")
    if len(parts) != 3:
        return None
    kind, name, perms = parts
    perm = _perm_bits(perms)
    if kind in {"u", "user"}:
        if name == "":
            return default, _ACL_USER_OBJ, perm, _ACL_UNDEFINED_ID
        uid = _resolve_uid(name)
        if uid is None:
            _LOG.debug("ACL user %s not found; skipping %s", name, spec)
            return None
        return default, _ACL_USER, perm, uid
    if kind in {"g", "group"}:
        if name == "":
            return default, _ACL_GROUP_OBJ, perm, _ACL_UNDEFINED_ID
        gid = _resolve_gid(name)
        if gid is None:
            _LOG.debug("ACL group %s not found; skipping %s", name, spec)
            return None
        return default, _ACL_GROUP, perm, gid
    if kind in {"o", "other"}:
        return default, _ACL_OTHER, perm, _ACL_UNDEFINED_ID
    if kind in {"m", "mask"}:
        return default, _ACL_MASK, perm, _ACL_UNDEFINED_ID
    return None


def _pack_acl(entries: list[tuple[int, int, int]]) -> bytes:
    return struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, perm, ident) for tag, perm, ident in entries
    )


def _finalize_acl_entries(
    mode: int, extras: list[tuple[int, int, int]]
) -> list[tuple[int, int, int]]:
    """Build a complete POSIX ACL in kernel order (see acl(5))."""
    user_obj = (mode >> 6) & 0o7
    group_obj = (mode >> 3) & 0o7
    other = mode & 0o7
    users: list[tuple[int, int, int]] = []
    groups: list[tuple[int, int, int]] = []
    mask_override: int | None = None
    for tag, perm, ident in extras:
        if tag == _ACL_USER_OBJ:
            user_obj = perm
        elif tag == _ACL_GROUP_OBJ:
            group_obj = perm
        elif tag == _ACL_OTHER:
            other = perm
        elif tag == _ACL_MASK:
            mask_override = perm
        elif tag == _ACL_USER:
            users.append((tag, perm, ident))
        elif tag == _ACL_GROUP:
            groups.append((tag, perm, ident))
    users.sort(key=lambda e: e[2])
    groups.sort(key=lambda e: e[2])
    entries: list[tuple[int, int, int]] = [
        (_ACL_USER_OBJ, user_obj, _ACL_UNDEFINED_ID),
        *users,
        (_ACL_GROUP_OBJ, group_obj, _ACL_UNDEFINED_ID),
        *groups,
    ]
    if users or groups or mask_override is not None:
        mask = mask_override if mask_override is not None else group_obj
        for _tag, perm, _ident in users + groups:
            mask |= perm
        entries.append((_ACL_MASK, mask, _ACL_UNDEFINED_ID))
    entries.append((_ACL_OTHER, other, _ACL_UNDEFINED_ID))
    return entries

def _apply_acl_xattr(path: Path, specs: tuple[str, ...]) -> bool:
    """Set POSIX ACLs via ``system.posix_acl_*`` xattrs (no setfacl binary)."""
    access_extras: list[tuple[int, int, int]] = []
    default_extras: list[tuple[int, int, int]] = []
    for spec in specs:
        parsed = _parse_acl_spec(spec)
        if parsed is None:
            continue
        is_default, tag, perm, ident = parsed
        (default_extras if is_default else access_extras).append((tag, perm, ident))

    if not access_extras and not default_extras:
        return False

    mode = path.stat().st_mode
    ok = True
    if access_extras:
        try:
            os.setxattr(
                path,
                "system.posix_acl_access",
                _pack_acl(_finalize_acl_entries(mode, access_extras)),
                follow_symlinks=True,
            )
        except OSError as exc:
            _LOG.debug("setxattr access ACL %s: %s", path, exc)
            ok = False
    if default_extras:
        try:
            os.setxattr(
                path,
                "system.posix_acl_default",
                _pack_acl(_finalize_acl_entries(mode | stat.S_IXUSR, default_extras)),
                follow_symlinks=True,
            )
        except OSError as exc:
            _LOG.debug("setxattr default ACL %s: %s", path, exc)
            ok = False
    return ok

def apply_acl(path: Path, *specs: str) -> bool:
    """Best-effort ACL update via ``setfacl`` or POSIX ACL xattrs."""
    if not specs:
        return True
    if shutil.which("setfacl"):
        cmd: list[str] = ["setfacl"]
        for spec in specs:
            cmd.extend(["-m", spec])
        cmd.append(str(path))
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _LOG.debug("setfacl %s: %s", path, exc)
        else:
            if proc.returncode == 0:
                return True
            _LOG.debug("setfacl %s failed: %s", path, proc.stderr.strip())
    return _apply_acl_xattr(path, specs)


def ensure_registrations_parent(
    root: Path,
    *,
    ops_group: str = DEFAULT_OPS_GROUP,
    submitters_group: str = DEFAULT_SUBMITTERS_GROUP,
    ops_user: str | None = None,
) -> Path:
    """Create ``root`` as a sticky 1770 drop box; grant ACL to submitters (+ ops).

    Mode/group/ACL changes are best-effort: ops ``init`` succeeds; a later
    ``register`` by a submitter must not fail merely because it cannot chmod
    an ops-owned parent.
    """
    root = Path(root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TokenStoreError(f"cannot create registrations dir {root}: {exc}") from exc

    try:
        mode = root.stat().st_mode
        if (mode & 0o7777) != 0o1770:
            os.chmod(root, 0o1770)
    except PermissionError:
        _LOG.debug("cannot chmod %s (ok when a submitter registers)", root)

    gid = _resolve_gid(submitters_group)
    if gid is not None:
        try:
            os.chown(root, -1, gid)
        except PermissionError:
            _LOG.debug("cannot chgrp %s to %s (ok when a submitter registers)", root, submitters_group)

    acl_specs = [
        f"g:{submitters_group}:rwx",
        f"d:g:{submitters_group}:rwx",
        "d:u::rwx",
        "d:g::---",
        "d:o::---",
    ]
    if _resolve_gid(ops_group) is not None:
        acl_specs[0:0] = [f"g:{ops_group}:rwx", f"d:g:{ops_group}:rwx"]
    if ops_user and _resolve_uid(ops_user) is not None:
        acl_specs.extend([f"u:{ops_user}:rwx", f"d:u:{ops_user}:rwx"])
    apply_acl(root, *acl_specs)

    mode = root.stat().st_mode
    if not (mode & stat.S_ISVTX):
        _LOG.warning(
            "%s is not sticky; another submitter may be able to remove registration dirs",
            root,
        )
    return root


@dataclass(frozen=True)
class RegisteredCredential:
    """One user's registered CADC proxy path and expiry."""

    user: str
    certificate: Path
    expires_at: float | None
    """Unix epoch seconds, or None if the PEM cannot be parsed."""

    @property
    def expired(self) -> bool:
        if self.expires_at is None:
            return True
        return time.time() >= self.expires_at

    def seconds_left(self, now: float | None = None) -> float:
        if self.expires_at is None:
            return -1.0
        return self.expires_at - (time.time() if now is None else now)


class TokenStore:
    """Filesystem store: ``registrations/<user>/cadcproxy.pem`` (+ Condor token)."""

    def __init__(
        self,
        root: Path,
        *,
        ops_group: str = DEFAULT_OPS_GROUP,
        submitters_group: str = DEFAULT_SUBMITTERS_GROUP,
        ops_user: str | None = None,
    ) -> None:
        self.root = Path(root)
        self.ops_group = ops_group
        self.submitters_group = submitters_group
        self.ops_user = ops_user

    def user_dir(self, user: str) -> Path:
        return self.root / safe_user(user)

    def certificate_path(self, user: str) -> Path:
        return self.user_dir(user) / CERTIFICATE_NAME

    def path_for(self, user: str) -> Path:
        """Path of the registered CADC proxy (alias for :meth:`certificate_path`)."""
        return self.certificate_path(user)

    def condor_token_path(self, user: str) -> Path:
        return self.user_dir(user) / CONDOR_TOKEN_NAME

    def _ops_read_acl(self) -> list[str]:
        specs: list[str] = []
        if _resolve_gid(self.ops_group) is not None:
            specs.append(f"g:{self.ops_group}:r-x")
        if self.ops_user and _resolve_uid(self.ops_user) is not None:
            specs.append(f"u:{self.ops_user}:r-x")
        return specs

    def _ops_file_acl(self) -> list[str]:
        specs: list[str] = []
        if _resolve_gid(self.ops_group) is not None:
            specs.append(f"g:{self.ops_group}:r--")
        if self.ops_user and _resolve_uid(self.ops_user) is not None:
            specs.append(f"u:{self.ops_user}:r--")
        return specs

    def ensure(self) -> None:
        ensure_registrations_parent(
            self.root,
            ops_group=self.ops_group,
            submitters_group=self.submitters_group,
            ops_user=self.ops_user,
        )

    def ensure_user_dir(self, user: str) -> Path:
        """Create ``<user>/`` owned by the caller; grant ops read ACL."""
        user = safe_user(user)
        # Best-effort parent fixups (ops). Submitters must not fail on chmod here.
        try:
            self.ensure()
        except TokenStoreError:
            if not self.root.is_dir():
                raise
            _LOG.debug("parent ensure failed; continuing with existing %s", self.root)

        directory = self.user_dir(user)
        try:
            directory.mkdir(parents=False, exist_ok=True)
        except FileNotFoundError as exc:
            raise TokenStoreError(
                f"registrations parent missing: {self.root}; ops must run canfar-pool init"
            ) from exc
        except PermissionError as exc:
            raise TokenStoreError(
                f"cannot create {directory}: need write on {self.root} "
                f"(group/ACL {self.submitters_group}). Ask ops to fix registrations permissions."
            ) from exc

        try:
            os.chmod(directory, 0o700)
        except PermissionError as exc:
            raise TokenStoreError(
                f"cannot chmod {directory}; registration directory must be owned by {user}"
            ) from exc

        acl = self._ops_read_acl()
        if acl:
            apply_acl(
                directory,
                *acl,
                "d:u::rw-",
                "d:g::---",
                "d:o::---",
                *([f"d:{s}" for s in acl]),
            )
        return directory

    def put_certificate(self, user: str, source: Path | str) -> RegisteredCredential:
        """Copy ``source`` PEM into the user's registration dir for ops to read."""
        user = safe_user(user)
        source = Path(source).expanduser()
        if not source.is_file():
            raise TokenStoreError(f"certificate not found: {source}")
        self.ensure_user_dir(user)
        dest = self.certificate_path(user)
        tmp = dest.with_suffix(".pem.tmp")
        shutil.copyfile(source, tmp)
        os.chmod(tmp, 0o600)
        tmp.replace(dest)
        os.chmod(dest, 0o600)
        file_acl = self._ops_file_acl()
        if file_acl:
            apply_acl(dest, *file_acl)
        # Remove obsolete bearer-token file if present from an older register.
        legacy = self.user_dir(user) / "skaha.json"
        legacy.unlink(missing_ok=True)
        expiry = certificate_expiry(dest)
        expires_at = expiry.timestamp() if expiry is not None else None
        return RegisteredCredential(user=user, certificate=dest, expires_at=expires_at)

    def get(self, user: str) -> RegisteredCredential | None:
        """Load the registered credential; identity is the directory name."""
        user = safe_user(user)
        path = self.certificate_path(user)
        if not path.is_file():
            return None
        expiry = certificate_expiry(path)
        expires_at = expiry.timestamp() if expiry is not None else None
        return RegisteredCredential(user=user, certificate=path, expires_at=expires_at)

    def delete(self, user: str) -> None:
        self.certificate_path(user).unlink(missing_ok=True)

    def list_users(self) -> list[str]:
        if not self.root.is_dir():
            return []
        names: list[str] = []
        for path in sorted(self.root.iterdir()):
            if not path.is_dir():
                continue
            try:
                names.append(safe_user(path.name))
            except TokenStoreError:
                continue
        return names

    def users_needing_condor_token(self) -> list[str]:
        """Users with a registered certificate but no Condor IDTOKEN yet."""
        needed: list[str] = []
        for user in self.list_users():
            if self.certificate_path(user).is_file() and not self.condor_token_path(user).is_file():
                needed.append(user)
        return needed

    def write_condor_token(self, user: str, token: str) -> Path:
        """Write a Condor IDTOKEN into the user's registration dir (ops only)."""
        user = safe_user(user)
        secret = token.strip()
        if not secret:
            raise TokenStoreError("empty Condor IDTOKEN")
        directory = self.user_dir(user)
        if not directory.is_dir():
            raise TokenStoreError(f"no registration directory for {user}")
        path = self.condor_token_path(user)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w") as handle:
            handle.write(secret + "\n")
        tmp.replace(path)
        os.chmod(path, 0o640)
        file_acl = self._ops_file_acl()
        apply_acl(path, "u::rw-", "g::r--", "o::---", *file_acl)
        return path
