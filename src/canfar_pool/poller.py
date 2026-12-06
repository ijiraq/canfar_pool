"""Read what the scheduler decides on: idle jobs and worker slots.

This is the part of cloudscheduler's ``condor_poller`` that is kept.  The
answers are used at once, so there is no database between the poll and
the decision.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Protocol

from .flavour import Demand, Flavour

__all__ = ["CondorPoller", "PoolState", "Poller", "Slot", "job_demand"]

_LOG = logging.getLogger(__name__)

_VANILLA = 5
_IDLE = 1
_RUNNING = 2


@dataclass(frozen=True)
class Slot:
    """One worker slot as the collector advertises it."""

    name: str
    flavour: Flavour | None
    image: str
    session_id: str
    worker: str
    state: str

    @property
    def unclaimed(self) -> bool:
        """Whether the slot is free to take an idle job right now."""
        return self.state == "Unclaimed"

    @property
    def demand(self) -> Demand | None:
        if self.flavour is None or not self.image:
            return None
        return Demand(self.image, self.flavour)


@dataclass
class PoolState:
    """Jobs waiting and slots present at one moment."""

    idle: Counter[Demand] = field(default_factory=Counter)
    """Idle payload jobs, by the image and session size they ask for."""

    running: int = 0
    """Payload jobs running."""

    slots: list[Slot] = field(default_factory=list)


class Poller(Protocol):
    """Where the scheduler gets the pool's state."""

    def poll(self) -> PoolState:
        """Return the pool's state now; raise if it cannot be read."""
        ...


def _number(ad: Any, attr: str) -> float | None:
    """Evaluate a job attribute that may be an expression."""
    try:
        value = ad.eval(attr)
    except Exception:  # noqa: BLE001 - missing or unevaluable
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def job_demand(ad: Any, default_image: str) -> Demand | None:
    """Return the image and flavour an idle job asks for.

    Jobs without ``CanfarImage`` use ``default_image`` (the schedd
    transform should already have set it; this is a belt-and-braces
    fallback).  Returns `None` when neither is available.
    """
    image = str(ad.get("CanfarImage") or default_image or "").strip()
    if not image:
        return None
    return Demand(image, Flavour.from_request(_number(ad, "RequestCpus"), _number(ad, "RequestMemory")))


class CondorPoller:
    """`Poller` backed by the pool's schedd and collector.

    Parameters
    ----------
    pool4 : `str`
        Only slots advertising this ``CanfarPool`` are counted.
    default_image : `str`
        Image used when a job has no ``CanfarImage``.
    """

    def __init__(self, pool4: str, default_image: str = "") -> None:
        self.pool4 = pool4
        self.default_image = default_image

    def poll(self) -> PoolState:
        import htcondor2

        state = PoolState()
        schedd = htcondor2.Schedd()
        for ad in schedd.query(constraint=f"JobUniverse == {_VANILLA} && JobStatus == {_IDLE}"):
            demand = job_demand(ad, self.default_image)
            if demand is not None:
                state.idle[demand] += 1
        state.running = len(
            schedd.query(
                constraint=f"JobUniverse == {_VANILLA} && JobStatus == {_RUNNING}",
                projection=["ClusterId"],
            )
        )
        collector = htcondor2.Collector()
        for ad in collector.query(
            htcondor2.AdTypes.Startd,
            constraint=f'CanfarPool == "{self.pool4}"',
            projection=[
                "Name",
                "State",
                "CanfarFlavour",
                "CanfarImage",
                "CanfarSessionId",
                "CanfarWorker",
            ],
        ):
            state.slots.append(
                Slot(
                    name=str(ad.get("Name", "")),
                    flavour=Flavour.from_name(str(ad.get("CanfarFlavour", ""))),
                    image=str(ad.get("CanfarImage", "")),
                    session_id=str(ad.get("CanfarSessionId", "")),
                    worker=str(ad.get("CanfarWorker", "")),
                    state=str(ad.get("State", "")),
                )
            )
        return state
