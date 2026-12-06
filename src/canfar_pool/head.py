"""Prepare the pool directory and run its head.

The head runs in the session where the user submits.  ``prepare`` creates
the signing key and pins the shared release; ``start`` resolves the Skaha
endpoint, renders configuration for this pod's address, records it in
``head.addr`` and starts ``condor_master``.  HTCondor binaries come from
the shared install under ``CANFAR_POOL_PREFIX`` (populated by
``tools/build_release.sh``).
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import signal
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

from .condor_config import write_configs
from .layout import PoolLayout, Settings
from .probe import local_ip
from .registry import RegistryError, resolve
from .release import glibc_version, install_prefix, pick_condor_root, resolve_release_dir

__all__ = [
    "PoolError",
    "condor_env",
    "ensure_endpoint",
    "master_pid",
    "prepare",
    "run_tool",
    "start",
    "stop",
]

_LOG = logging.getLogger(__name__)
_DOWNLOADS = "https://htcss-downloads.chtc.wisc.edu/tarball"


class PoolError(RuntimeError):
    """The pool could not be prepared, started or stopped."""


def condor_env(layout: PoolLayout, settings: Settings, config: Path | None = None) -> dict[str, str]:
    """Return a clean environment for the pool's HTCondor programs."""
    release = pick_condor_root(layout.release_dir(settings))
    return {
        "PATH": f"{release}/bin:{release}/sbin:/usr/local/bin:/usr/bin:/bin",
        "HOME": os.environ.get("HOME", "/"),
        "USER": os.environ.get("USER", ""),
        "LOGNAME": os.environ.get("USER", ""),
        "CONDOR_CONFIG": str(config or layout.head_config),
    }


def run_tool(
    layout: PoolLayout,
    tool: str,
    *args: str,
    settings: Settings | None = None,
    check: bool = True,
    timeout: float = 60,
) -> subprocess.CompletedProcess[str]:
    """Run one of the pool's HTCondor programs and return the result."""
    settings = settings or layout.load_settings()
    release = pick_condor_root(layout.release_dir(settings))
    for sub in ("bin", "sbin"):
        path = release / sub / tool
        if path.exists():
            break
    else:
        raise PoolError(f"{tool} not found under {release}; publish with tools/build_release.sh")
    proc = subprocess.run(
        [str(path), *args],
        env=condor_env(layout, settings),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        raise PoolError(f"{tool} {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc


def _platform_name() -> str:
    version = glibc_version()
    return "x86_64_Debian13" if version is not None and version >= (2, 38) else "x86_64_AlmaLinux8"


def _platform_dir_name() -> str:
    return "deb13" if _platform_name() == "x86_64_Debian13" else "el8"


def _tarball_name(version: str, platform: str) -> str:
    return f"condor-{version}-{platform}-stripped.tar.gz"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _fetch_and_unpack_condor(target: Path, version: str, platform: str) -> None:
    """Download and unpack a stripped HTCondor release into ``target``."""
    if (target / "sbin" / "condor_master").exists():
        return
    target.mkdir(parents=True, exist_ok=True)
    series = ".".join(version.split(".")[:2])
    url = f"{_DOWNLOADS}/{series}/{version}/release"
    name = _tarball_name(version, platform)
    with urllib.request.urlopen(f"{url}/sha256sum.txt", timeout=60) as response:
        sums = response.read().decode()
    expected = next((line.split()[0] for line in sums.splitlines() if line.strip().endswith(name)), None)
    if expected is None:
        raise PoolError(f"{name} is not listed in {url}/sha256sum.txt")
    tarball = target.parent / name
    if not tarball.exists() or _sha256(tarball) != expected:
        _LOG.info("downloading %s/%s", url, name)
        tmp = tarball.with_suffix(".part")
        with urllib.request.urlopen(f"{url}/{name}", timeout=600) as response, tmp.open("wb") as out:
            while block := response.read(1 << 20):
                out.write(block)
        if _sha256(tmp) != expected:
            tmp.unlink()
            raise PoolError(f"checksum of downloaded {name} does not match sha256sum.txt")
        tmp.replace(tarball)
    with tarfile.open(tarball) as archive:
        top = archive.getnames()[0].split("/")[0]
        unpack_root = target.parent
        if not (unpack_root / top / "sbin" / "condor_master").exists():
            _LOG.info("unpacking %s", tarball.name)
            archive.extractall(unpack_root, filter="tar")
        src = unpack_root / top
    libexec_lib = src / "usr" / "libexec" / "lib"
    if (src / "usr" / "libexec" / "condor").is_dir() and not libexec_lib.exists():
        libexec_lib.symlink_to("../lib")
    # Point target at the unpacked tree via rename/symlink of contents.
    if target.exists() and not target.is_symlink():
        # Copy-by-symlink: replace empty dir with link to unpacked top.
        try:
            target.rmdir()
        except OSError:
            pass
    if target.is_symlink() or target.exists():
        if target.is_symlink() and os.readlink(target) == str(src.resolve()):
            return
        if target.is_symlink():
            target.unlink()
    if not target.exists():
        target.symlink_to(src.resolve())


def ensure_condor(settings: Settings) -> Path:
    """Return a usable HTCondor tree, downloading into the prefix if needed."""
    release_dir = Path(settings.release_dir) if settings.release_dir else resolve_release_dir()
    try:
        return pick_condor_root(release_dir)
    except FileNotFoundError:
        pass
    prefix = install_prefix() or release_dir
    platform = _platform_name()
    dest = prefix / "condor" / _platform_dir_name()
    _LOG.info("HTCondor not found; installing %s into %s", platform, dest)
    _fetch_and_unpack_condor(dest, settings.condor_version, platform)
    current = prefix / "condor" / "current"
    if current.is_symlink() or current.exists():
        if current.is_symlink():
            current.unlink()
        elif current.is_dir():
            pass
        else:
            current.unlink()
    if not current.exists():
        current.symlink_to(_platform_dir_name())
    return pick_condor_root(release_dir)


def ensure_endpoint(layout: PoolLayout, settings: Settings) -> tuple[str, list[str]]:
    """Resolve the Skaha URL and cache it; return ``(url, problems)``."""
    problems: list[str] = []
    try:
        url = resolve(settings.registry_url, settings.skaha_uri)
        layout.save_endpoint(url, source="registry")
        return url, problems
    except RegistryError as exc:
        cached = layout.load_endpoint()
        if cached:
            problems.append(f"registry unavailable ({exc}); using cached endpoint {cached}")
            return cached, problems
        raise PoolError(f"cannot resolve Skaha endpoint: {exc}") from exc


def _make_signing_key(layout: PoolLayout) -> None:
    for directory in (layout.secrets, layout.passwords, layout.tokens):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    if layout.signing_key.exists():
        return
    fd = os.open(layout.signing_key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(secrets.token_hex(32))


def _make_token(layout: PoolLayout, settings: Settings) -> None:
    if layout.token.exists():
        return
    proc = run_tool(layout, "condor_token_create", "-identity", settings.identity, "-key", "POOL", settings=settings)
    token = proc.stdout.strip()
    if not token:
        raise PoolError("condor_token_create printed no token")
    fd = os.open(layout.token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(token + "\n")


def _make_dirs(layout: PoolLayout, settings: Settings) -> None:
    local = layout.head_local(settings)
    for directory in (
        layout.etc,
        layout.spool,
        layout.head_log,
        layout.worker_log,
        local / "execute",
        local / "lock",
        local / "run",
    ):
        directory.mkdir(parents=True, exist_ok=True)


def prepare(layout: PoolLayout, settings: Settings) -> Settings:
    """Create pool directories, pin the release, and ensure Condor is present."""
    layout.root.mkdir(parents=True, exist_ok=True)
    if not settings.release_dir:
        settings.release_dir = str(resolve_release_dir())
    ensure_condor(settings)
    layout.save_settings(settings)
    _make_dirs(layout, settings)
    _make_signing_key(layout)
    write_configs(layout, settings, local_ip())
    _make_token(layout, settings)
    return settings


def _pid_file(layout: PoolLayout, settings: Settings) -> Path:
    return layout.head_local(settings) / "run" / "master.pid"


def master_pid(layout: PoolLayout, settings: Settings) -> int | None:
    """Return the pid of this session's ``condor_master``, if it is alive."""
    try:
        pid = int(_pid_file(layout, settings).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    try:
        os.kill(pid, 0)
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return pid if b"condor_master" in cmdline else None


def _head_answers(layout: PoolLayout, settings: Settings) -> bool:
    proc = run_tool(layout, "condor_status", "-schedd", "-af", "Name", settings=settings, check=False, timeout=30)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def start(
    layout: PoolLayout,
    settings: Settings | None = None,
    wait: float = 90.0,
    scheduler: bool = True,
) -> tuple[str, int]:
    """Start the head in this session; return its address."""
    settings = settings or layout.load_settings()
    if not settings.default_image or not settings.images:
        raise PoolError("no image enabled; pass an image to `canfar-pool start`")
    if not settings.release_dir:
        settings.release_dir = str(resolve_release_dir())
    try:
        condor = ensure_condor(settings)
    except (PoolError, FileNotFoundError, OSError) as exc:
        raise PoolError(f"HTCondor is not available: {exc}") from exc
    if not (condor / "sbin" / "condor_master").exists():
        raise PoolError(f"condor_master not found under {condor}")
    if not layout.signing_key.exists():
        prepare(layout, settings)
        settings = layout.load_settings()
    if (pid := master_pid(layout, settings)) is not None:
        raise PoolError(f"condor_master is already running in this session (pid {pid})")

    ensure_endpoint(layout, settings)
    layout.save_settings(settings)

    ip = local_ip()
    _make_dirs(layout, settings)
    write_configs(layout, settings, ip, scheduler)
    _make_token(layout, settings)

    proc = subprocess.run(
        [str(condor / "sbin" / "condor_master"), "-pidfile", str(_pid_file(layout, settings))],
        env=condor_env(layout, settings),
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
        if (pid := master_pid(layout, settings)) is not None:
            os.kill(pid, signal.SIGTERM)
        raise PoolError(
            f"no schedd in the collector after {wait:.0f}s; master stopped, see the logs in {layout.head_log}"
        )

    tmp = layout.head_addr.with_suffix(".tmp")
    tmp.write_text(f"{ip}:{settings.port}\n")
    tmp.replace(layout.head_addr)
    try:
        from .pools import register

        register(layout, settings, state="running_here")
    except OSError as exc:
        _LOG.warning("could not update pool registry: %s", exc)
    return ip, settings.port


def stop(layout: PoolLayout, wait: float = 120.0) -> bool:
    """Stop the head's daemons; return whether a master was running."""
    settings = layout.load_settings()
    pid = master_pid(layout, settings)
    if pid is None:
        try:
            from .pools import mark_stopped

            mark_stopped(layout, settings)
        except OSError:
            pass
        return False
    proc = run_tool(layout, "condor_off", "-fast", "-master", settings=settings, check=False, timeout=60)
    if proc.returncode != 0:
        _LOG.warning("condor_off failed (%s); sending SIGQUIT to %d", proc.stderr.strip(), pid)
        os.kill(pid, signal.SIGQUIT)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if master_pid(layout, settings) is None:
            try:
                from .pools import mark_stopped

                mark_stopped(layout, settings)
            except OSError as exc:
                _LOG.warning("could not update pool registry: %s", exc)
            return True
        time.sleep(2)
    raise PoolError(f"condor_master (pid {pid}) still running after {wait:.0f}s")
