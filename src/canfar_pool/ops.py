"""Prepare, start, stop, register, and mint for the canfar-pool head."""

from __future__ import annotations

import getpass
import logging
import os
import secrets
import signal
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .auth import default_certificate
from .condor_config import write_configs
from .head import PoolError, _head_answers, condor_env, ensure_condor, ensure_endpoint, run_tool
from .layout import PoolLayout, Settings
from .probe import local_ip, tcp_open
from .release import resolve_release_dir
from .token_store import TokenStoreError, ensure_registrations_parent

__all__ = [
    "master_pid",
    "mint_user_condor_token",
    "prepare",
    "refuse_if_held_elsewhere",
    "register_user",
    "restart",
    "start",
    "stop",
]

_LOG = logging.getLogger(__name__)


def _pid_file(layout: PoolLayout) -> Path:
    return layout.head_local / "run" / "master.pid"


def master_pid(layout: PoolLayout) -> int | None:
    """Return the pid of this host's ``condor_master``, if it is alive."""
    try:
        pid = int(_pid_file(layout).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    try:
        os.kill(pid, 0)
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return pid if b"condor_master" in cmdline else None


def _make_dirs(layout: PoolLayout, settings: Settings) -> None:
    local = layout.head_local
    var = layout.root / "var"
    try:
        var.mkdir(mode=0o755, exist_ok=True)
        metadata = var.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise PoolError(f"{var} must be a directory owned by the pool service account")
        mode = stat.S_IMODE(metadata.st_mode)
        if mode & 0o022:
            # Workers validate this parent before trusting retirement requests.
            var.chmod(mode & ~0o022, follow_symlinks=False)
    except OSError as exc:
        raise PoolError(f"cannot prepare pool state directory {var}: {exc}") from exc

    for directory in (
        layout.etc,
        layout.spool,
        layout.head_log,
        layout.worker_log,
        layout.user_caps_dir,
        local / "execute",
        local / "lock",
        local / "run",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    ensure_registrations_parent(
        layout.registrations_dir,
        ops_group=settings.ops_group,
        submitters_group=settings.submitters_group,
    )


def _restrict_credential_mode(path: Path, mode: int, is_expected_type: Callable[[int], bool]) -> None:
    metadata = path.lstat()
    if not is_expected_type(metadata.st_mode) or metadata.st_uid != os.geteuid():
        raise PoolError(f"{path} must be owned by the pool service account and have the expected file type")
    if stat.S_IMODE(metadata.st_mode) != mode:
        path.chmod(mode, follow_symlinks=False)


def _prepare_head_credentials(layout: PoolLayout) -> None:
    """Keep the pool signing key and daemon tokens readable only by the service account."""
    try:
        # Submitter IDTOKENS are stored separately under var/idtokens.
        for directory in (layout.secrets, layout.passwords, layout.tokens):
            directory.mkdir(mode=0o700, exist_ok=True)
            _restrict_credential_mode(directory, 0o700, stat.S_ISDIR)

        try:
            fd = os.open(layout.signing_key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as handle:
                handle.write(secrets.token_hex(32))
        _restrict_credential_mode(layout.signing_key, 0o600, stat.S_ISREG)

        for token in layout.tokens.iterdir():
            if not token.name.startswith("."):
                _restrict_credential_mode(token, 0o600, stat.S_ISREG)
    except OSError as exc:
        raise PoolError(f"cannot prepare private HTCondor credentials: {exc}") from exc


def prepare(layout: PoolLayout, settings: Settings) -> Settings:
    """Create pool directories, pin the release, signing key, and configs."""
    layout.root.mkdir(parents=True, exist_ok=True)
    if not settings.release_dir:
        settings.release_dir = str(resolve_release_dir())
    ensure_condor(settings)
    layout.save_settings(settings)
    _make_dirs(layout, settings)
    _prepare_head_credentials(layout)
    layout.token_store(settings).ensure_token_dir()
    write_configs(layout, settings, local_ip(), scheduler=True)
    if not layout.service_token.exists():
        mint_user_condor_token(layout, settings, settings.service_user, dest=layout.service_token)
    return settings


def mint_user_condor_token(
    layout: PoolLayout,
    settings: Settings,
    user: str,
    dest: Path | None = None,
) -> Path:
    """Create an IDTOKEN for ``user@domain`` and write it to ``dest``.

    Only the ops-owned scheduler / ``init`` should call this.  The identity is
    always ``user`` as given (callers must pass the registration directory
    name, not a client-supplied alias).
    """
    identity = settings.user_identity(user)
    proc = run_tool(
        layout,
        "condor_token_create",
        "-identity",
        identity,
        "-key",
        "POOL",
        settings=settings,
    )
    token = proc.stdout.strip()
    if not token:
        raise PoolError("condor_token_create printed no token")
    if dest is None:
        return layout.token_store(settings).write_condor_token(user, token)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(token + "\n")
    return dest


def register_user(
    layout: PoolLayout,
    settings: Settings,
    certificate: Path | str | None = None,
) -> Path:
    """Self-register: copy the login user's CADC proxy into the registration dir.

    Default source is ``$HOME/.ssl/cadcproxy.pem``.  Does **not** mint a Condor
    IDTOKEN (that requires the POOL signing key, held only by ops).  The
    scheduler mints ``$USER@domain`` on a later poll.

    Returns the stored ``cadcproxy.pem`` under ``var/registrations/<user>/``.
    """
    user = getpass.getuser()
    source = Path(certificate).expanduser() if certificate else default_certificate()
    store = layout.token_store(settings)
    try:
        record = store.put_certificate(user, source)
    except TokenStoreError:
        raise
    _LOG.info(
        "registered certificate for %s from %s (expires_at=%s); Condor IDTOKEN pending scheduler mint",
        user,
        source,
        f"{record.expires_at:.0f}" if record.expires_at is not None else "unknown",
    )
    return record.certificate


def refuse_if_held_elsewhere(layout: PoolLayout) -> None:
    """Raise if ``head.addr`` points at a live head in another session.

    Local ``master_pid`` is checked by callers first.  An empty or dead
    ``head.addr`` is allowed so a new session can ``restart`` after the
    previous pod exited.
    """
    addr = layout.read_head_addr()
    if addr is None:
        return
    host, port = addr
    if tcp_open(host, port):
        raise PoolError(
            f"head already running at {host}:{port} in another session; "
            "run `canfar-pool stop` there, or wait until the address is "
            "unreachable and then `canfar-pool restart`"
        )


def start(
    layout: PoolLayout,
    settings: Settings | None = None,
    wait: float = 90.0,
    scheduler: bool = True,
) -> tuple[str, int]:
    """Start the head in this session; return its address."""
    settings = settings or layout.load_settings()
    if not settings.release_dir:
        settings.release_dir = str(resolve_release_dir())
    try:
        condor = ensure_condor(settings)
    except (PoolError, FileNotFoundError, OSError) as exc:
        raise PoolError(f"HTCondor is not available: {exc}") from exc
    if not layout.signing_key.exists():
        prepare(layout, settings)
        settings = layout.load_settings()
    if (pid := master_pid(layout)) is not None:
        raise PoolError(f"condor_master is already running on this host (pid {pid})")
    refuse_if_held_elsewhere(layout)

    _prepare_head_credentials(layout)
    ensure_endpoint(layout, settings)
    layout.save_settings(settings)
    _make_dirs(layout, settings)
    ip = local_ip()
    write_configs(layout, settings, ip, scheduler=scheduler)

    proc = subprocess.run(
        [str(condor / "sbin" / "condor_master"), "-pidfile", str(_pid_file(layout))],
        env=condor_env(layout, settings, config=layout.head_config),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise PoolError(f"condor_master exited with {proc.returncode}; see {layout.head_log}/MasterLog")

    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if _head_answers(layout, settings):
            break
        time.sleep(3)
    else:
        if (pid := master_pid(layout)) is not None:
            os.kill(pid, signal.SIGTERM)
        raise PoolError(f"no schedd after {wait:.0f}s; see logs in {layout.head_log}")

    tmp = layout.head_addr.with_suffix(".tmp")
    tmp.write_text(f"{ip}:{settings.port}\n")
    tmp.replace(layout.head_addr)
    return ip, settings.port


def restart(
    layout: PoolLayout,
    settings: Settings | None = None,
    wait: float = 90.0,
    scheduler: bool = True,
) -> tuple[str, int]:
    """Restart the head in this session after the previous container died.

    Spool and queued jobs are kept.  Raises if a master is already local or
    ``head.addr`` still answers elsewhere.
    """
    settings = settings or layout.load_settings()
    if (pid := master_pid(layout)) is not None:
        raise PoolError(f"condor_master is already running on this host (pid {pid})")
    return start(layout, settings, wait=wait, scheduler=scheduler)


def stop(layout: PoolLayout, wait: float = 120.0) -> bool:
    """Stop the head's daemons; return whether a master was running."""
    settings = layout.load_settings()
    pid = master_pid(layout)
    if pid is None:
        try:
            layout.head_addr.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    proc = run_tool(layout, "condor_off", "-fast", "-master", settings=settings, check=False, timeout=60)
    if proc.returncode != 0:
        _LOG.warning("condor_off failed; sending SIGQUIT to %d", pid)
        os.kill(pid, signal.SIGQUIT)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if master_pid(layout) is None:
            try:
                layout.head_addr.unlink(missing_ok=True)
            except OSError:
                pass
            return True
        time.sleep(2)
    raise PoolError(f"condor_master (pid {pid}) still running after {wait:.0f}s")
