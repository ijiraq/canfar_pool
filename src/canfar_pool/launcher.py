"""Launch worker sessions: the Skaha counterpart of ``vm_create``."""

from __future__ import annotations

import itertools
import time

from .flavour import Flavour
from .image import slug
from .layout import PoolLayout, Settings
from .release import install_prefix
from .skaha import SessionClient

__all__ = ["Launcher"]

_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
# Skaha session names are limited; keep the base (before -<replica>) short.
_MAX_BASE = 45


def _base36(number: int) -> str:
    digits = ""
    while number:
        number, rem = divmod(number, 36)
        digits = _DIGITS[rem] + digits
    return digits or "0"


class Launcher:
    """Create headless sessions that run ``libexec/startd.sh``.

    Parameters
    ----------
    layout : `PoolLayout`
        The pool directory the workers join.
    settings : `Settings`
        The pool settings.
    client : `SessionClient`
        Where sessions are created.
    """

    def __init__(self, layout: PoolLayout, settings: Settings, client: SessionClient) -> None:
        self.layout = layout
        self.settings = settings
        self.client = client
        self._counter = itertools.count()

    def batch_base(self, image: str, flavour: Flavour) -> str:
        """Return a new base name for one create request.

        Skaha names the sessions of a request ``<base>-1`` .. ``<base>-N``.
        The base carries the image slug and flavour so a session's size and
        image can be read from its name, and a time stamp so names stay
        unique across restarts of the scheduler.
        """
        stamp = _base36(int(time.time() * 10) * 100 + next(self._counter) % 100)
        base = f"{self.layout.session_prefix}{slug(image)}-{flavour.name}-{stamp}"
        if len(base) > _MAX_BASE:
            # Drop readable slug body but keep the 6-hex digest suffix.
            digest = slug(image).rsplit("-", 1)[-1]
            base = f"{self.layout.session_prefix}{digest}-{flavour.name}-{stamp}"
        return base[:_MAX_BASE]

    def launch(self, image: str, flavour: Flavour, count: int) -> tuple[str, list[str]]:
        """Create ``count`` workers of one image and flavour.

        Returns
        -------
        base : `str`
            Base name of the batch.
        ids : `list` [`str`]
            Session ids Skaha accepted.
        """
        base = self.batch_base(image, flavour)
        # canfar suffixes replica names only when there is more than one.
        name = base if count > 1 else f"{base}-1"
        release_dir = self.settings.release_dir
        prefix = install_prefix()
        if prefix is None and release_dir:
            # Published: …/canfar-pool/releases/<ver> → prefix two levels up.
            from pathlib import Path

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
