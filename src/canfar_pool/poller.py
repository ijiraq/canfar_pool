"""Poll the schedd: idle jobs and slots, keyed by Owner."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Protocol

from .flavour import Demand, Flavour

__all__ = [
    "CondorPoller",
    "OwnedDemand",
    "PoolState",
    "Slot",
    "hold_owner_idle_jobs",
    "job_demand",
    "owned_job_demand",
]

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
    activity: str = ""
    retirement_supported: bool = False

    @property
    def unclaimed(self) -> bool:
        return self.state == "Unclaimed"

    @property
    def available(self) -> bool:
        return self.unclaimed or (self.state == "Claimed" and self.activity == "Idle")

    @property
    def demand(self) -> Demand | None:
        if self.flavour is None or not self.image:
            return None
        return Demand(self.image, self.flavour)


@dataclass(frozen=True, order=True)
class OwnedDemand:
    """Idle work for one submitter: owner, image, flavour."""

    owner: str
    image: str
    flavour: Flavour

    @property
    def key(self) -> str:
        return f"{self.owner} {self.image} {self.flavour.name}"

    @property
    def demand(self) -> Demand:
        return Demand(self.image, self.flavour)


@dataclass
class PoolState:
    idle: Counter[OwnedDemand] = field(default_factory=Counter)
    running: int = 0
    slots: list[Slot] = field(default_factory=list)
    slot_owners: dict[str, str] = field(default_factory=dict)
    """Map slot name → CanfarOwner."""


class Poller(Protocol):
    def poll(self) -> PoolState: ...


def _number(ad: Any, attr: str) -> float | None:
    try:
        value = ad.eval(attr)
    except Exception:  # noqa: BLE001
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def job_demand(ad: Any, default_image: str = "") -> Demand | None:
    """Return the image and flavour an idle job asks for."""
    image = str(ad.get("CanfarImage") or default_image or "").strip()
    if not image:
        return None
    return Demand(image, Flavour.from_request(_number(ad, "RequestCpus"), _number(ad, "RequestMemory")))


def owned_job_demand(ad: Any, default_image: str = "") -> OwnedDemand | None:
    owner = str(ad.get("Owner") or "").strip()
    if not owner:
        return None
    base = job_demand(ad, default_image)
    if base is None:
        return None
    return OwnedDemand(owner, base.image, base.flavour)


class CondorPoller:
    """Poller for the multi-user schedd (all owners)."""

    def __init__(self, default_image: str = "") -> None:
        self.default_image = default_image

    def poll(self) -> PoolState:
        import htcondor2

        state = PoolState()
        schedd = htcondor2.Schedd()
        for ad in schedd.query(constraint=f"JobUniverse == {_VANILLA} && JobStatus == {_IDLE}"):
            demand = owned_job_demand(ad, self.default_image)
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
            constraint='CanfarPool == "shared"',
            projection=[
                "Name",
                "State",
                "Activity",
                "CanfarRetirement",
                "CanfarFlavour",
                "CanfarImage",
                "CanfarSessionId",
                "CanfarWorker",
                "CanfarOwner",
            ],
        ):
            name = str(ad.get("Name", ""))
            owner = str(ad.get("CanfarOwner", ""))
            state.slot_owners[name] = owner
            state.slots.append(
                Slot(
                    name=name,
                    flavour=Flavour.from_name(str(ad.get("CanfarFlavour", ""))),
                    image=str(ad.get("CanfarImage", "")),
                    session_id=str(ad.get("CanfarSessionId", "")),
                    worker=str(ad.get("CanfarWorker", "")),
                    state=str(ad.get("State", "")),
                    activity=str(ad.get("Activity", "")),
                    retirement_supported=ad.get("CanfarRetirement") == "true",
                )
            )
        return state


def hold_owner_idle_jobs(owner: str, reason: str) -> int:
    """Hold idle vanilla jobs for ``owner``; return how many were acted on."""
    import htcondor2

    schedd = htcondor2.Schedd()
    constraint = f'Owner == "{owner}" && JobUniverse == {_VANILLA} && JobStatus == {_IDLE}'
    result = schedd.act(htcondor2.JobAction.Hold, constraint, reason=reason)
    try:
        return int(result.get("TotalSuccess", 0))
    except (AttributeError, TypeError, ValueError):
        return 0
