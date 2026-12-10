"""Pool directory layout and durable settings.

One pool tree (public or private by path). Default root is
``$CANFAR_POOL_DIR``, else ``$CANFAR_SHARED_POOL_DIR`` (deprecated alias),
else ``~/canfar-condor-server``.

Settings are stored as ``etc/pool.json``. If only legacy ``etc/server.json``
exists, it is loaded and the next save writes ``pool.json``.
"""

from __future__ import annotations

import getpass
import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .token_store import TokenStore

__all__ = [
    "DEFAULT_DOMAIN",
    "DEFAULT_POOL_DIR",
    "PACKAGE_ROOT",
    "PoolLayout",
    "Settings",
    "default_pool_dir",
    "pool_dir_from_env",
]

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DOMAIN = "canfar-shared"
DEFAULT_POOL_DIR = Path.home() / "canfar-condor-server"


def default_pool_dir() -> Path:
    """Return the default pool directory (``~/canfar-condor-server``)."""
    return DEFAULT_POOL_DIR


def pool_dir_from_env() -> Path:
    """Return ``$CANFAR_POOL_DIR``, else deprecated ``$CANFAR_SHARED_POOL_DIR``, else default."""
    raw = os.environ.get("CANFAR_POOL_DIR") or os.environ.get("CANFAR_SHARED_POOL_DIR")
    if raw:
        return Path(raw)
    return Path(DEFAULT_POOL_DIR)


@dataclass
class Settings:
    """Durable settings for the Condor + Skaha launcher service."""

    domain: str = DEFAULT_DOMAIN
    """Condor TRUST/UID/FILESYSTEM domain for all submitters."""

    service_user: str = field(default_factory=getpass.getuser)
    """Unix account that runs condor_master and the multi-tenant launcher."""

    port: int = 9618
    default_image: str = ""
    """Applied by schedd JOB_TRANSFORM when a vanilla job omits ``CanfarImage``."""

    require_spool: bool = False
    """Require submit-side spooling for new vanilla jobs."""

    default_max_workers: int = 20
    """Cap applied when auto-enabling a new CanfarImage for a user."""

    max_cores: int = 32
    max_ram_gb: int = 192
    flex_ram_gb: int = 32
    """Condor MEMORY (GB) advertised by flexible workers; jobs may use up to this."""
    max_new_per_cycle: int = 20
    create_concurrency: int = 4
    poll_interval: int = 30
    max_pool_workers: int = 0
    """Pool-wide session limit. Zero leaves admission uncapped across owners."""

    soft_drain: bool = True
    """Retire workers that exceed an image cap or are needed for a capacity handoff."""

    max_drain_per_cycle: int = 20
    """Maximum retirement requests per scheduler poll across all owners."""

    noclaim_shutdown: int = 600
    register_timeout: int = 600
    job_lease: int = 300
    max_job_starts: int = 10
    use_ccb: bool = True
    http_timeout: int = 120
    registry_url: str = "https://www.canfar.net/reg/resource-caps"
    skaha_uri: str = "ivo://cadc.nrc.ca/skaha"
    memory_margin: float = 0.05
    release_dir: str = ""
    condor_version: str = "24.0.21"
    """HTCondor release version when downloading into the install prefix."""

    token_ttl: int = 7 * 24 * 3600
    hold_on_expired_token: bool = True
    """Hold that owner's idle jobs when the registered certificate is missing/expired."""

    ops_group: str = "canfar-condor-ops"
    submitters_group: str = "skaha-users"

    @property
    def identity(self) -> str:
        """Condor identity of the service daemons."""
        return f"{self.service_user}@{self.domain}"

    def user_identity(self, user: str) -> str:
        """Condor identity minted for a submitter."""
        return f"{user}@{self.domain}"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Settings:
        known = {f.name for f in fields(cls)}
        cleaned = {k: v for k, v in data.items() if k in known}
        return cls(**cleaned)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PoolLayout:
    """Paths inside the pool directory."""

    root: Path

    @property
    def etc(self) -> Path:
        return self.root / "etc"

    @property
    def settings_file(self) -> Path:
        return self.etc / "pool.json"

    @property
    def legacy_settings_file(self) -> Path:
        """Pre-unification settings path."""
        return self.etc / "server.json"

    @property
    def endpoint_file(self) -> Path:
        return self.etc / "skaha_endpoint.json"

    @property
    def head_config(self) -> Path:
        return self.etc / "condor_config.head"

    @property
    def worker_config(self) -> Path:
        return self.etc / "condor_config.worker"

    @property
    def env_file(self) -> Path:
        return self.etc / "pool_env.sh"

    @property
    def scheduler_env_file(self) -> Path:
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
        """Condor daemon token dir under ``secrets/`` (mode 0700; not client-readable)."""
        return self.secrets / "tokens.d"

    @property
    def client_tokens(self) -> Path:
        """Submitter IDTOKENs (``$USER@$domain``); traversable by ``submitters_group``."""
        return self.root / "var" / "idtokens"

    @property
    def service_token(self) -> Path:
        return self.tokens / "service.token"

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
        return self.root / "head.addr"

    @property
    def status_file(self) -> Path:
        return self.root / "scheduler_status.json"

    @property
    def registrations_dir(self) -> Path:
        """Sticky drop box: ``var/registrations/<user>/{cadcproxy.pem,condor.idtoken}``."""
        return self.root / "var" / "registrations"

    @property
    def retirement_dir(self) -> Path:
        return self.root / "var" / "worker-retirements"

    @property
    def user_caps_dir(self) -> Path:
        return self.root / "var" / "user-caps"

    @property
    def head_local(self) -> Path:
        """Durable LOCAL_DIR for the head (under the pool tree)."""
        return self.root / "run" / "head"

    def token_store(self, settings: Settings | None = None) -> TokenStore:
        settings = settings or self.load_settings()
        return TokenStore(
            self.registrations_dir,
            ops_group=settings.ops_group,
            submitters_group=settings.submitters_group,
            ops_user=settings.service_user,
            token_dir=self.client_tokens,
            token_domain=settings.domain,
            legacy_token_dirs=(self.tokens,),
        )

    def user_caps_file(self, user: str) -> Path:
        return self.user_caps_dir / f"{user}.json"

    def session_prefix(self, user: str) -> str:
        """Skaha session name prefix for one owner's workers."""
        safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in user)[:8]
        return f"cfs-{safe}-"

    def release_dir(self, settings: Settings) -> Path:
        if settings.release_dir:
            return Path(settings.release_dir)
        return PACKAGE_ROOT

    def condor_release(self, settings: Settings) -> Path:
        return self.release_dir(settings) / "condor" / "current"

    def startd_script(self, settings: Settings) -> Path:
        return self.release_dir(settings) / "libexec" / "startd.sh"

    def scheduler_script(self, settings: Settings) -> Path:
        return self.release_dir(settings) / "libexec" / "scheduler.sh"

    def _settings_path(self) -> Path:
        if self.settings_file.exists():
            return self.settings_file
        if self.legacy_settings_file.exists():
            return self.legacy_settings_file
        return self.settings_file

    def load_settings(self) -> Settings:
        path = self._settings_path()
        if not path.exists():
            return Settings()
        return Settings.from_dict(json.loads(path.read_text()))

    def save_settings(self, settings: Settings) -> None:
        self.etc.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(settings.to_dict(), indent=2) + "\n")
        tmp.replace(self.settings_file)

    def settings_mtime(self) -> float:
        path = self._settings_path()
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def load_user_caps(self, user: str) -> dict[str, int]:
        path = self.user_caps_file(user)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        images = data.get("images", data)
        if not isinstance(images, dict):
            return {}
        out: dict[str, int] = {}
        for key, value in images.items():
            try:
                out[str(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return out

    def save_user_caps(self, user: str, images: dict[str, int]) -> None:
        self.user_caps_dir.mkdir(parents=True, exist_ok=True)
        path = self.user_caps_file(user)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"user": user, "images": images}, indent=2) + "\n")
        tmp.replace(path)

    def enable_user_image(self, user: str, image: str, max_workers: int) -> dict[str, int]:
        images = self.load_user_caps(user)
        images[image] = max_workers
        self.save_user_caps(user, images)
        return images

    def load_endpoint(self) -> str | None:
        if not self.endpoint_file.exists():
            return None
        try:
            data = json.loads(self.endpoint_file.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        url = data.get("url")
        return str(url) if url else None

    def save_endpoint(self, url: str, source: str = "registry") -> None:
        self.etc.mkdir(parents=True, exist_ok=True)
        tmp = self.endpoint_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"url": url, "source": source}, indent=2) + "\n")
        tmp.replace(self.endpoint_file)

    def read_head_addr(self) -> tuple[str, int] | None:
        try:
            text = self.head_addr.read_text().strip()
        except OSError:
            return None
        if ":" not in text:
            return None
        host, _, port_s = text.rpartition(":")
        try:
            return host, int(port_s)
        except ValueError:
            return None
