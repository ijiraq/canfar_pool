"""Session sizes.

A job's ``RequestCpus`` / ``RequestMemory`` picks the size of the Skaha
session it runs on, named ``c<cores>-m<ramGB>``.  Memory is rounded up to
whole GB because that is what Skaha sells.  The worker's ``START``
expression applies the same rounding, so a worker only runs jobs of the
flavour it was launched for.

When ``RequestMemory`` is missing or below 1 GB (HTCondor's default of 1 MB
counts), the flavour is ``flex``: the launcher omits both ``cores`` and
``ram`` so Skaha uses its flexible allocation (small request, burst to the
server limit).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

__all__ = ["Demand", "Flavour"]

_NAME = re.compile(r"c(\d+)-m(\d+)")
_FLEX_IN_NAME = re.compile(r"(?:^|-)flex(?:-|$)")
# Below 1 GB → flexible.  Covers omit (Condor default 1 MB) and BPS
# ``requestMemory: 0`` (falsy, so ctrl_bps_htcondor writes no request_memory).
_FLEX_MEMORY_MB = 1024


@dataclass(frozen=True, order=True)
class Flavour:
    """A session size: whole cores and whole GB of RAM, or flexible.

    ``ram_gb == 0`` means flexible (``name`` is ``flex``).
    """

    cores: int
    ram_gb: int

    @property
    def flexible(self) -> bool:
        return self.ram_gb == 0

    @property
    def name(self) -> str:
        return "flex" if self.flexible else f"c{self.cores}-m{self.ram_gb}"

    @property
    def ram_mb(self) -> int:
        return self.ram_gb * 1024

    @classmethod
    def from_request(cls, request_cpus: float | None, request_memory_mb: float | None) -> Flavour:
        """Return the flavour of a job asking for this much.

        Missing or sub-GB ``RequestMemory`` → flexible.  A missing or
        non-positive CPU request counts as 1 core (fixed flavours only;
        flexible always launches as Skaha-flexible, advertising 1 CPU).
        """
        if request_memory_mb is None or request_memory_mb < _FLEX_MEMORY_MB:
            return cls(1, 0)
        cores = max(1, math.ceil(request_cpus or 1))
        ram_gb = max(1, math.ceil(request_memory_mb / 1024))
        return cls(cores, ram_gb)

    @classmethod
    def from_name(cls, name: str) -> Flavour | None:
        """Parse ``flex`` or ``c<cores>-m<ramGB>``; return `None` when neither."""
        if name == "flex":
            return cls(1, 0)
        match = _NAME.fullmatch(name)
        if match is None:
            return None
        return cls(int(match.group(1)), int(match.group(2)))

    @classmethod
    def in_session_name(cls, session_name: str, prefix: str = "") -> Flavour | None:
        """Find the flavour in a worker session name.

        Worker sessions are named
        ``cfs-<owner>-<slug>-c<cores>-m<ramGB>-<batch>-<n>`` or
        ``…-flex-<batch>-<n>``.
        """
        body = session_name[len(prefix) :] if prefix and session_name.startswith(prefix) else session_name
        if _FLEX_IN_NAME.search(body):
            return cls(1, 0)
        match = _NAME.search(body)
        if match is None:
            return None
        return cls(int(match.group(1)), int(match.group(2)))


@dataclass(frozen=True, order=True)
class Demand:
    """Idle work the scheduler launches workers for: one image and one flavour."""

    image: str
    flavour: Flavour

    @property
    def key(self) -> str:
        """Stable label for status rows and logs."""
        return f"{self.image} {self.flavour.name}"
