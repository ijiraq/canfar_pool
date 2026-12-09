"""Launch Skaha workers for the shared server (per-owner client + prefix)."""

from __future__ import annotations

import itertools
import time
from pathlib import Path

from .flavour import Flavour
from .image import slug
from .release import install_prefix
from .layout import PoolLayout, Settings
from .skaha import SessionClient

__all__ = ["Launcher"]

_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_MAX_BASE = 45


def _base36(number: int) -> str:
    digits = ""
    while number:
        number, rem = divmod(number, 36)
        digits = _DIGITS[rem] + digits
    return digits or "0"


class Launcher:
    """Create headless sessions that join the pool schedd."""

    def __init__(
        self,
        layout: PoolLayout,
        settings: Settings,
        client: SessionClient,
        owner: str,
    ) -> None:
        self.layout = layout
        self.settings = settings
        self.client = client
        self.owner = owner
        self._counter = itertools.count()

    def batch_base(self, image: str, flavour: Flavour) -> str:
        stamp = _base36(int(time.time() * 10) * 100 + next(self._counter) % 100)
        prefix = self.layout.session_prefix(self.owner)
        base = f"{prefix}{slug(image)}-{flavour.name}-{stamp}"
        if len(base) > _MAX_BASE:
            digest = slug(image).rsplit("-", 1)[-1]
            base = f"{prefix}{digest}-{flavour.name}-{stamp}"
        return base[:_MAX_BASE]

    def launch(self, image: str, flavour: Flavour, count: int) -> tuple[str, list[str]]:
        base = self.batch_base(image, flavour)
        name = base if count > 1 else f"{base}-1"
        release_dir = self.settings.release_dir
        prefix = install_prefix()
        if prefix is None and release_dir:
            candidate = Path(release_dir).resolve().parent.parent
            if (candidate / "condor").is_dir():
                prefix = candidate
        env = {
            "CANFAR_POOL_BASE": base,
            "CANFAR_POOL_IMAGE": image,
            "CANFAR_POOL_CORES": str(flavour.cores),
            "CANFAR_POOL_RAM_GB": str(flavour.ram_gb),
            "CANFAR_POOL_MEMORY_MARGIN": str(self.settings.memory_margin),
            "CANFAR_POOL_RELEASE": release_dir,
            # Workers need the shared worker config + head address.
            "CANFAR_POOL_DIR": str(self.layout.root),
        }
        if prefix is not None:
            env["CANFAR_POOL_PREFIX"] = str(prefix)
        ids = self.client.create(
            name=name,
            image=image,
            cores=flavour.cores,
            ram=flavour.ram_gb,
            cmd="bash",
            args=f"{self.layout.startd_script(self.settings)} {self.layout.root}",
            env=env,
            replicas=count,
        )
        return base, ids
