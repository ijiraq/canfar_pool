"""Fakes for the scheduler tests: no HTCondor and no Skaha is contacted."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from canfar_pool.flavour import Demand, Flavour
from canfar_pool.image import slug
from canfar_pool.layout import PoolLayout, Settings
from canfar_pool.poller import PoolState, Slot
from canfar_pool.scheduler import Scheduler

C1M4 = Flavour(1, 4)
C10M32 = Flavour(10, 32)
IMAGE = "images.canfar.net/lsst/sciplat-lab:20261107"
IMAGE2 = "images.canfar.net/skaha/astroml:latest"


class FakePoller:
    """Returns whatever state the test has set."""

    def __init__(self) -> None:
        self.state = PoolState()
        self.error: Exception | None = None
        self.default_image = IMAGE

    def poll(self) -> PoolState:
        if self.error is not None:
            raise self.error
        return self.state

    def set_idle(self, image: str = IMAGE, **counts: int) -> None:
        """Set idle jobs, e.g. ``set_idle(c1_m4=3)``."""
        self.state.idle = Counter(
            {
                Demand(image, Flavour.from_name(name.replace("_", "-"))): n
                for name, n in counts.items()
            }
        )

    def add_slot(self, session: dict[str, Any], state: str = "Unclaimed", image: str = IMAGE) -> None:
        """Advertise a slot for a session of `FakeSkaha`."""
        name = session["name"]
        self.state.slots.append(
            Slot(
                name=f"slot1@{name}",
                flavour=Flavour.in_session_name(name),
                image=image,
                session_id=session["id"],
                worker=name,
                state=state,
            )
        )


class FakeSkaha:
    """A Skaha whose listing only changes when the test says so."""

    def __init__(self) -> None:
        self.creates: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.listing: list[dict[str, Any]] = []
        self.unpublished: list[dict[str, Any]] = []
        self.create_error: Exception | None = None
        self.list_error: Exception | None = None
        self._next_id = 0

    def create(self, **kwargs: Any) -> list[str]:
        self.creates.append(kwargs)
        if self.create_error is not None:
            raise self.create_error
        replicas = kwargs.get("replicas", 1)
        ids = []
        for n in range(1, replicas + 1):
            self._next_id += 1
            sid = f"s{self._next_id}"
            name = kwargs["name"] if replicas == 1 else f"{kwargs['name']}-{n}"
            self.unpublished.append({"id": sid, "name": name, "status": "Pending"})
            ids.append(sid)
        return ids

    def publish(self, status: str = "Pending") -> list[dict[str, Any]]:
        rows = [dict(row, status=status) for row in self.unpublished]
        self.listing.extend(rows)
        self.unpublished.clear()
        return rows

    def add(self, name: str, status: str = "Running") -> dict[str, Any]:
        self._next_id += 1
        row = {"id": f"s{self._next_id}", "name": name, "status": status}
        self.listing.append(row)
        return row

    def list_headless(self) -> list[dict[str, Any]]:
        if self.list_error is not None:
            raise self.list_error
        return [dict(row) for row in self.listing]

    def destroy(self, ids: list[str]) -> None:
        self.destroyed.extend(ids)
        self.listing = [row for row in self.listing if row["id"] not in ids]

    @property
    def requested(self) -> int:
        return sum(call.get("replicas", 1) for call in self.creates)


class ManualExecutor:
    def __init__(self) -> None:
        self.pending: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    def submit(self, func: Callable[..., Any], *args: Any) -> None:
        self.pending.append((func, args))

    def run_all(self) -> int:
        calls, self.pending = self.pending, []
        for func, args in calls:
            func(*args)
        return len(calls)

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        self.pending.clear()


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Rig:
    """A scheduler wired to fakes."""

    def __init__(self, root: Path, **overrides: Any) -> None:
        self.layout = PoolLayout(root)
        images = overrides.pop("images", {IMAGE: overrides.pop("max_workers", 200)})
        default_image = overrides.pop("default_image", IMAGE)
        self.settings = Settings(user="tester", default_image=default_image, images=images, **overrides)
        self.layout.save_settings(self.settings)
        self.poller = FakePoller()
        self.poller.default_image = default_image
        self.skaha = FakeSkaha()
        self.executor = ManualExecutor()
        self.clock = Clock()
        self.cert_expiry: datetime | None = datetime.fromtimestamp(self.clock.now, UTC) + timedelta(days=5)
        self.scheduler = Scheduler(
            self.layout,
            self.settings,
            self.poller,
            self.skaha,
            executor=self.executor,  # type: ignore[arg-type]
            clock=self.clock,
            cert_expiry=lambda: self.cert_expiry,
        )

    def session_name(self, flavour: Flavour = C1M4, image: str = IMAGE, tag: str = "abc") -> str:
        return f"{self.layout.session_prefix}{slug(image)}-{flavour.name}-{tag}-1"

    def step(self) -> dict[str, Any]:
        return self.scheduler.step()

    def demand_key(self, flavour: Flavour = C1M4, image: str = IMAGE) -> str:
        return Demand(image, flavour).key


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


@pytest.fixture
def make_rig(tmp_path: Path) -> Callable[..., Rig]:
    def _make(**overrides: Any) -> Rig:
        return Rig(tmp_path, **overrides)

    return _make
