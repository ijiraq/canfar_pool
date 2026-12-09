"""Session sizes.

A job's ``RequestCpus`` / ``RequestMemory`` picks the size of the Skaha
session it runs on, named ``c<cores>-m<ramGB>``.  Memory is rounded up to
whole GB because that is what Skaha sells.  The worker's ``START``
expression applies the same rounding, so a worker only runs jobs of the
flavour it was launched for.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

__all__ = ["Demand", "Flavour"]

_NAME = re.compile(r"c(\d+)-m(\d+)")


@dataclass(frozen=True, order=True)
class Flavour:
    """A session size: whole cores and whole GB of RAM."""

    cores: int
    ram_gb: int

    @property
    def name(self) -> str:
        return f"c{self.cores}-m{self.ram_gb}"

    @property
    def ram_mb(self) -> int:
        return self.ram_gb * 1024

    @classmethod
    def from_request(cls, request_cpus: float | None, request_memory_mb: float | None) -> Flavour:
        """Return the flavour of a job asking for this much.

        A missing or non-positive request counts as 1 core / 1 GB.
        """
        cores = max(1, math.ceil(request_cpus or 1))
        ram_gb = max(1, math.ceil((request_memory_mb or 1) / 1024))
        return cls(cores, ram_gb)

    @classmethod
    def from_name(cls, name: str) -> Flavour | None:
        """Parse ``c<cores>-m<ramGB>``; return `None` when it is not one."""
        match = _NAME.fullmatch(name)
        if match is None:
            return None
        return cls(int(match.group(1)), int(match.group(2)))

    @classmethod
    def in_session_name(cls, session_name: str, prefix: str = "") -> Flavour | None:
        """Find the flavour in a worker session name.

        Worker sessions are named
        ``cfs-<owner>-<slug>-c<cores>-m<ramGB>-<batch>-<n>``.
        """
        body = session_name[len(prefix) :] if prefix and session_name.startswith(prefix) else session_name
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
