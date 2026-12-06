"""Where the pool keeps its files, and the settings that describe it.

Everything the head and the workers share lives in one directory on
``/arc``: the rendered configuration, the signing key, the schedd spool
and the logs.  The HTCondor binaries and the Python package come from the
shared install under ``/arc/share/.../canfar-pool``.  Per-session scratch
(locks, execute directories) stays on ``/scratch``.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_POOL_DIR",
    "PACKAGE_ROOT",
    "PoolLayout",
    "Settings",
    "default_pool_dir",
    "pool_dir_from_env",
]

PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def default_pool_dir(user: str | None = None) -> Path:
    """Return ``/arc/home/<user>/canfar-pool``."""
    return Path("/arc/home") / (user or getpass.getuser()) / "canfar-pool"


DEFAULT_POOL_DIR = str(default_pool_dir())


def pool_dir_from_env() -> Path:
    """Return the pool directory: ``$CANFAR_POOL_DIR`` or the default."""
    return Path(os.environ.get("CANFAR_POOL_DIR", DEFAULT_POOL_DIR))


@dataclass
class Settings:
    """Settings of one pool, stored as ``etc/pool.json``."""

    user: str = field(default_factory=getpass.getuser)
    """The one user whose jobs this pool runs."""

    default_image: str = ""
    """Image used when a job does not set ``CanfarImage``."""

    images: dict[str, int] = field(default_factory=dict)
    """Enabled images and the most workers each may have at once."""

    port: int = 9618
    """Shared port of the head's daemons."""

    condor_version: str = "24.0.21"
    """HTCondor release version in the shared install."""

    poll_interval: int = 30
    """Seconds between scheduler polls."""

    max_new_per_cycle: int = 64
    """Most sessions requested for one (image, flavour) in one poll."""

    create_batch: int = 16
    """Most replicas in one create request."""

    create_concurrency: int = 4
    """Create requests sent to Skaha at the same time."""

    create_cooldown: int = 300
    """Seconds an (image, flavour) is left alone after a create failed."""

    register_timeout: int = 900
    """Seconds a Running session may go without a slot before it is deleted."""

    noclaim_shutdown: int = 600
    """Seconds an unclaimed worker waits for a job before it exits."""

    max_cores: int = 16
    max_ram_gb: int = 192
    """Largest session the Skaha server accepts."""

    memory_margin: float = 0.05
    """Fraction of a session's memory kept free: the worker's guard kills
    the job when less is left.  A pod that reaches its limit is killed
    whole, worker and all, so the job has to be stopped before that.  Never
    less than 256 MB."""

    job_lease: int = 300
    """Seconds a job whose worker vanished is waited for before it is
    queued again."""

    max_job_starts: int = 10
    """Starts after which a job without its own retry limit is held."""

    use_ccb: bool = True
    """Workers register with the head's CCB, so the head never has to
    open a connection to a worker."""

    http_timeout: int = 120
    """Seconds before a Skaha request is abandoned."""

    registry_url: str = "https://www.canfar.net/reg/resource-caps"
    """IVOA resource-caps document that lists Skaha."""

    skaha_uri: str = "ivo://cadc.nrc.ca/skaha"
    """Registry URI of the Skaha service this pool uses."""

    certificate: str = str(Path.home() / ".ssl" / "cadcproxy.pem")
    """X.509 proxy passed to the canfar client on every request."""

    release_dir: str = ""
    """Absolute path of the canfar-pool release this pool was started with.
    Empty until the first ``start``; then fixed so a newer ``current``
    symlink does not change code under a running head."""

    @property
    def domain(self) -> str:
        """Trust, UID and filesystem domain of the pool."""
        return f"canfar-pool-{self.user}"

    @property
    def identity(self) -> str:
        """Identity every daemon and tool of the pool authenticates as."""
        return f"{self.user}@{self.domain}"

    @property
    def max_workers(self) -> int:
        """Sum of per-image caps (for status summaries)."""
        return sum(self.images.values()) if self.images else 0

    def enable_image(self, image: str, max_workers: int) -> None:
        """Add or update an image cap; the first image becomes the default."""
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")
        self.images[image] = max_workers
        if not self.default_image:
            self.default_image = image

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Settings:
        known = {f.name for f in fields(cls)}
        cleaned = {k: v for k, v in data.items() if k in known}
        if "images" in cleaned and cleaned["images"] is None:
            cleaned["images"] = {}
        return cls(**cleaned)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PoolLayout:
    """Paths inside a pool directory."""

    root: Path

    @property
    def pool4(self) -> str:
        """Four hex digits that distinguish this pool directory for one user."""
        return hashlib.sha1(str(self.root.resolve()).encode()).hexdigest()[:4]

    @property
    def session_prefix(self) -> str:
        """Prefix of the Skaha session names this pool owns."""
        return f"cfp-{self.pool4}-"

    @property
    def etc(self) -> Path:
        return self.root / "etc"

    @property
    def settings_file(self) -> Path:
        return self.etc / "pool.json"

    @property
    def endpoint_file(self) -> Path:
        """Cached Skaha client base URL from the last successful registry lookup."""
        return self.etc / "skaha_endpoint.json"

    @property
    def head_config(self) -> Path:
        return self.etc / "condor_config.head"

    @property
    def worker_config(self) -> Path:
        return self.etc / "condor_config.worker"

    @property
    def env_file(self) -> Path:
        """Shell file a user sources before ``condor_submit`` / ``bps submit``."""
        return self.etc / "pool_env.sh"

    @property
    def scheduler_env_file(self) -> Path:
        """Shell file the scheduler daemon sources before it starts."""
        return self.etc / "scheduler_env.sh"

    @property
    def secrets(self) -> Path:
        return self.root / "secrets"

    @property
    def passwords(self) -> Path:
        return self.secrets / "passwords.d"

    @property
    def signing_key(self) -> Path:
        return self.passwords / "POOL"

    @property
    def tokens(self) -> Path:
        return self.secrets / "tokens.d"

    @property
    def token(self) -> Path:
        return self.tokens / "pool.token"

    @property
    def spool(self) -> Path:
        return self.root / "spool"

    @property
    def log(self) -> Path:
        return self.root / "log"

    @property
    def head_log(self) -> Path:
        return self.log / "head"

    @property
    def worker_log(self) -> Path:
        return self.log / "workers"

    @property
    def head_addr(self) -> Path:
        """One line, ``<ip>:<port>``, written by the head when it starts."""
        return self.root / "head.addr"

    @property
    def status_file(self) -> Path:
        """What the scheduler saw and did on its last poll."""
        return self.root / "scheduler_status.json"

    def release_dir(self, settings: Settings) -> Path:
        """Directory of the canfar-pool release this pool uses."""
        if settings.release_dir:
            return Path(settings.release_dir)
        return PACKAGE_ROOT

    def condor_release(self, settings: Settings) -> Path:
        """Unpacked HTCondor tree (``bin``, ``sbin``, ``lib``, …)."""
        return self.release_dir(settings) / "condor" / "current"

    def startd_script(self, settings: Settings) -> Path:
        return self.release_dir(settings) / "libexec" / "startd.sh"

    def scheduler_script(self, settings: Settings) -> Path:
        return self.release_dir(settings) / "libexec" / "scheduler.sh"

    def memguard_script(self, settings: Settings) -> Path:
        return self.release_dir(settings) / "libexec" / "memguard.py"

    def head_local(self, settings: Settings) -> Path:
        """Session-local directory of the head's daemons."""
        return Path("/scratch") / f"canfar-pool-{settings.user}" / "head"

    def load_settings(self) -> Settings:
        if not self.settings_file.exists():
            return Settings()
        return Settings.from_dict(json.loads(self.settings_file.read_text()))

    def save_settings(self, settings: Settings) -> None:
        self.etc.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(settings.to_dict(), indent=2) + "\n")
        tmp.replace(self.settings_file)

    def settings_mtime(self) -> float:
        try:
            return self.settings_file.stat().st_mtime
        except OSError:
            return 0.0

    def read_head_addr(self) -> tuple[str, int] | None:
        try:
            host, _, port = self.head_addr.read_text().strip().partition(":")
        except OSError:
            return None
        if not host or not port.isdigit():
            return None
        return host, int(port)

    def load_endpoint(self) -> str | None:
        try:
            data = json.loads(self.endpoint_file.read_text())
        except (OSError, ValueError):
            return None
        url = data.get("url")
        return str(url) if url else None

    def save_endpoint(self, url: str, *, source: str) -> None:
        self.etc.mkdir(parents=True, exist_ok=True)
        payload = {"url": url, "source": source}
        tmp = self.endpoint_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        tmp.replace(self.endpoint_file)
