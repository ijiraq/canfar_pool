"""The scheduler loop: launch worker sessions for idle jobs.

This is cloudscheduler's ``csmain`` reduced to one user and one cloud.
Each poll it compares, per image and session size, the idle jobs against
the workers that could take them, and asks Skaha for the difference.
Workers retire themselves when they find no work, so there is no
scale-down decision to make here; the loop only removes sessions that
started but never joined the pool.

``etc/pool.json`` is reloaded whenever its mtime changes, so enabling an
image or changing a cap applies on the next poll without restarting the
head.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .auth import certificate_expiry
from .flavour import Demand, Flavour
from .head import ensure_endpoint
from .image import slug
from .launcher import Launcher
from .layout import PoolLayout, Settings, pool_dir_from_env
from .poller import CondorPoller, Poller, PoolState
from .skaha import SessionClient, SkahaClient

__all__ = ["Scheduler", "main"]

_LOG = logging.getLogger(__name__)

_ALIVE = ("Pending", "Running")

# How long a session that Skaha accepted may be missing from the session
# listing before it is taken to be gone.
_LISTING_GRACE = 120.0

# Warn when the credential that launches sessions has less than this left.
_CERT_WARNING = 24 * 3600.0


@dataclass(frozen=True)
class _Session:
    id: str
    name: str
    status: str
    demand: Demand | None


@dataclass(frozen=True)
class _Accepted:
    """A session a create request returned, not yet seen in the listing."""

    demand: Demand
    at: float


class Scheduler:
    """Keep enough worker sessions alive for the idle jobs."""

    def __init__(
        self,
        layout: PoolLayout,
        settings: Settings,
        poller: Poller,
        client: SessionClient,
        launcher: Launcher | None = None,
        executor: Executor | None = None,
        clock: Callable[[], float] = time.time,
        cert_expiry: Callable[[], datetime | None] | None = None,
    ) -> None:
        self.layout = layout
        self.settings = settings
        self.poller = poller
        self.client = client
        self.launcher = launcher or Launcher(layout, settings, client)
        self.executor = executor or ThreadPoolExecutor(
            max_workers=settings.create_concurrency, thread_name_prefix="canfar-create"
        )
        self.clock = clock
        self.cert_expiry = cert_expiry or (lambda: certificate_expiry(settings.certificate))

        self._lock = threading.Lock()
        self._in_flight: Counter[Demand] = Counter()
        self._accepted: dict[str, _Accepted] = {}
        self._cooldown: dict[Demand, float] = {}
        self._create_errors: dict[Demand, str] = {}
        self._unregistered_since: dict[str, float] = {}
        self._stop = threading.Event()
        self._settings_mtime = layout.settings_mtime()
        self.launched_total = 0
        self.reaped_total = 0
        self.endpoint_problems: list[str] = []

    def _reload_settings(self) -> None:
        mtime = self.layout.settings_mtime()
        if mtime == self._settings_mtime:
            return
        try:
            settings = self.layout.load_settings()
        except (OSError, ValueError) as exc:
            _LOG.error("cannot reload %s: %s", self.layout.settings_file, exc)
            return
        _LOG.info(
            "reloaded settings: %d image(s), default=%s",
            len(settings.images),
            settings.default_image or "(none)",
        )
        self.settings = settings
        self.launcher.settings = settings
        if hasattr(self.poller, "default_image"):
            self.poller.default_image = settings.default_image  # type: ignore[attr-defined]
        self._settings_mtime = mtime

    def step(self) -> dict[str, Any]:
        """Poll once, launch what is missing, and return the status written."""
        self._reload_settings()
        now = self.clock()
        problems = list(self.endpoint_problems)
        problems += self._credential_problems(now)

        try:
            state = self.poller.poll()
        except Exception as exc:  # noqa: BLE001 - any failure means: do nothing
            _LOG.error("cannot read the pool: %s", exc)
            problems.append(f"cannot read the HTCondor pool: {exc}")
            return self._write_status(now, {}, {}, 0, problems)

        try:
            sessions = self._list_sessions()
        except Exception as exc:  # noqa: BLE001
            _LOG.error("cannot list Skaha sessions: %s", exc)
            problems.append(f"cannot list Skaha sessions: {exc}")
            return self._write_status(now, {}, {}, 0, problems)

        with self._lock:
            for sid in list(self._accepted):
                if sid in sessions or now - self._accepted[sid].at > _LISTING_GRACE:
                    del self._accepted[sid]
            accepted = dict(self._accepted)
            in_flight = Counter(self._in_flight)
            for demand in [d for d, until in self._cooldown.items() if until <= now]:
                del self._cooldown[demand]
                self._create_errors.pop(demand, None)
            cooling = dict(self._cooldown)
            problems += [f"{d.key}: {msg}" for d, msg in sorted(self._create_errors.items())]

        registered_ids = {slot.session_id for slot in state.slots if slot.session_id}
        registered_names = {slot.worker for slot in state.slots if slot.worker}

        def registered(session: _Session) -> bool:
            return session.id in registered_ids or session.name in registered_names

        starting: Counter[Demand] = Counter()
        for session in sessions.values():
            if session.demand is not None and not registered(session):
                starting[session.demand] += 1
        for entry in accepted.values():
            starting[entry.demand] += 1

        live_names = {session.name for session in sessions.values()}
        slots: Counter[Demand] = Counter()
        unclaimed: Counter[Demand] = Counter()
        for slot in state.slots:
            demand = slot.demand
            if demand is None:
                continue
            if slot.session_id not in sessions and slot.worker not in live_names:
                continue
            slots[demand] += 1
            unclaimed[demand] += slot.unclaimed

        # Per-image occupancy for caps.
        by_image_sessions: Counter[str] = Counter()
        for session in sessions.values():
            if session.demand is not None:
                by_image_sessions[session.demand.image] += 1
        for entry in accepted.values():
            by_image_sessions[entry.demand.image] += 1
        for demand, count in in_flight.items():
            by_image_sessions[demand.image] += count

        rows: dict[str, dict[str, int]] = {}
        image_rows: dict[str, dict[str, Any]] = {
            image: {"max_workers": cap, "sessions": by_image_sessions[image], "launched": 0}
            for image, cap in self.settings.images.items()
        }
        demands = set(state.idle) | set(starting) | set(slots) | set(in_flight)
        for demand in sorted(demands):
            idle = state.idle[demand]
            need = idle - unclaimed[demand] - starting[demand] - in_flight[demand]
            launch = 0
            enabled = demand.image in self.settings.images
            cap = self.settings.images.get(demand.image, 0)
            room = cap - by_image_sessions[demand.image]
            if need > 0:
                if not enabled:
                    problems.append(
                        f"{idle} idle job(s) ask for image {demand.image!r}, "
                        "which is not enabled; run `canfar-pool start <image> --max-workers N`"
                    )
                elif demand.flavour.cores > self.settings.max_cores or demand.flavour.ram_gb > self.settings.max_ram_gb:
                    problems.append(
                        f"{idle} idle job(s) ask for {demand.flavour.name}, larger than any session "
                        f"(c{self.settings.max_cores}-m{self.settings.max_ram_gb}); they cannot run"
                    )
                elif demand not in cooling:
                    launch = max(0, min(need, room, self.settings.max_new_per_cycle))
            if launch:
                by_image_sessions[demand.image] += launch
                image_rows.setdefault(
                    demand.image, {"max_workers": cap, "sessions": by_image_sessions[demand.image], "launched": 0}
                )
                image_rows[demand.image]["launched"] = image_rows[demand.image].get("launched", 0) + launch
                image_rows[demand.image]["sessions"] = by_image_sessions[demand.image]
                self._launch(demand, launch)
            rows[demand.key] = {
                "idle": idle,
                "slots": slots[demand],
                "unclaimed": unclaimed[demand],
                "starting": starting[demand],
                "in_flight": in_flight[demand],
                "launched": launch,
            }

        total = len(sessions) + len(accepted) + sum(in_flight.values())
        problems += self._reap(now, sessions, registered)
        return self._write_status(now, rows, image_rows, total, problems, state)

    def _credential_problems(self, now: float) -> list[str]:
        expiry = self.cert_expiry()
        if expiry is None:
            return [f"no CADC certificate found at {self.settings.certificate}"]
        left = expiry.timestamp() - now
        if left <= 0:
            return [f"the CADC certificate at {self.settings.certificate} has expired"]
        if left < _CERT_WARNING:
            return [f"the CADC certificate expires in {left / 3600:.1f} h"]
        return []

    def _image_from_name(self, name: str) -> str | None:
        """Match a session name's slug against enabled images."""
        prefix = self.layout.session_prefix
        if not name.startswith(prefix):
            return None
        rest = name[len(prefix) :]
        # Prefer longer slugs first so a prefix of another does not win.
        candidates = sorted(self.settings.images, key=lambda img: len(slug(img)), reverse=True)
        for image in candidates:
            tag = slug(image)
            if rest.startswith(tag + "-"):
                return image
        # Fallback: 6-hex digest only (used when the name was truncated).
        for image in candidates:
            digest = slug(image).rsplit("-", 1)[-1]
            if rest.startswith(digest + "-"):
                return image
        return None

    def _list_sessions(self) -> dict[str, _Session]:
        """Return this pool's live worker sessions, by id."""
        prefix = self.layout.session_prefix
        sessions: dict[str, _Session] = {}
        for row in self.client.list_headless():
            name = str(row.get("name", ""))
            status = str(row.get("status", ""))
            if not name.startswith(prefix) or status not in _ALIVE:
                continue
            sid = str(row.get("id", ""))
            flavour = Flavour.in_session_name(name, prefix)
            image = self._image_from_name(name)
            demand = Demand(image, flavour) if image and flavour else None
            sessions[sid] = _Session(sid, name, status, demand)
        return sessions

    def _launch(self, demand: Demand, count: int) -> None:
        _LOG.info("%s: launching %d worker(s)", demand.key, count)
        while count > 0:
            batch = min(count, self.settings.create_batch)
            count -= batch
            with self._lock:
                self._in_flight[demand] += batch
            self.executor.submit(self._create_batch, demand, batch)

    def _create_batch(self, demand: Demand, count: int) -> None:
        ids: list[str] = []
        error: str | None = None
        try:
            base, ids = self.launcher.launch(demand.image, demand.flavour, count)
            _LOG.info("%s: created %d/%d session(s) with base %s", demand.key, len(ids), count, base)
            if len(ids) < count:
                error = f"Skaha accepted {len(ids)} of {count} sessions"
        except Exception as exc:  # noqa: BLE001 - canfar raises many types
            error = f"create failed: {exc}"
            _LOG.error("%s: %s", demand.key, error)
        now = self.clock()
        with self._lock:
            for sid in ids:
                self._accepted[sid] = _Accepted(demand, now)
            self._in_flight[demand] -= count
            if self._in_flight[demand] <= 0:
                del self._in_flight[demand]
            self.launched_total += len(ids)
            if error is not None:
                self._cooldown[demand] = now + self.settings.create_cooldown
                self._create_errors[demand] = error

    def _reap(
        self, now: float, sessions: dict[str, _Session], registered: Callable[[_Session], bool]
    ) -> list[str]:
        overdue: list[str] = []
        for sid, session in sessions.items():
            if session.status != "Running" or registered(session):
                self._unregistered_since.pop(sid, None)
                continue
            since = self._unregistered_since.setdefault(sid, now)
            if now - since > self.settings.register_timeout:
                overdue.append(sid)
        for sid in [s for s in self._unregistered_since if s not in sessions]:
            del self._unregistered_since[sid]
        if not overdue:
            return []
        names = ", ".join(sessions[sid].name for sid in overdue)
        _LOG.warning(
            "deleting %d session(s) with no slot after %ds: %s",
            len(overdue),
            self.settings.register_timeout,
            names,
        )
        try:
            self.client.destroy(overdue)
        except Exception as exc:  # noqa: BLE001
            _LOG.error("cannot delete sessions: %s", exc)
            return [f"cannot delete {len(overdue)} session(s) that never joined the pool: {exc}"]
        for sid in overdue:
            del self._unregistered_since[sid]
        self.reaped_total += len(overdue)
        return []

    def _write_status(
        self,
        now: float,
        rows: dict[str, dict[str, int]],
        images: dict[str, dict[str, Any]],
        sessions: int,
        problems: list[str],
        state: PoolState | None = None,
    ) -> dict[str, Any]:
        status: dict[str, Any] = {
            "time": now,
            "demands": rows,
            "images": images,
            "sessions": sessions,
            "running": state.running if state is not None else None,
            "launched_total": self.launched_total,
            "reaped_total": self.reaped_total,
            "problems": problems,
        }
        try:
            tmp = self.layout.status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(status, indent=2) + "\n")
            tmp.replace(self.layout.status_file)
        except OSError as exc:
            _LOG.error("cannot write %s: %s", self.layout.status_file, exc)
        return status

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        _LOG.info(
            "scheduler started: pool %s, images=%s, poll every %ds",
            self.layout.pool4,
            list(self.settings.images),
            self.settings.poll_interval,
        )
        last_summary = ""
        while not self._stop.is_set():
            try:
                status = self.step()
            except Exception:  # noqa: BLE001 - one bad poll must not end the loop
                _LOG.exception("poll failed")
            else:
                summary = "; ".join(
                    f"{name} idle={row['idle']} slots={row['slots']} starting={row['starting']}"
                    for name, row in sorted(status["demands"].items())
                )
                for problem in status["problems"]:
                    summary += f"; PROBLEM {problem}"
                if summary != last_summary:
                    _LOG.info("%s", summary or "nothing queued, no workers")
                    last_summary = summary
            self._stop.wait(self.settings.poll_interval)
        self.executor.shutdown(wait=False, cancel_futures=True)
        _LOG.info("scheduler stopped")


def _setup_logging(layout: PoolLayout, verbose: bool) -> None:
    layout.head_log.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        layout.head_log / "SchedulerLog", maxBytes=20 * 1024 * 1024, backupCount=2
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%m/%d/%y %H:%M:%S"))
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(handler)
    for noisy in ("httpx", "httpx2", "httpcore", "canfar"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _build_client(layout: PoolLayout, settings: Settings) -> tuple[SkahaClient, list[str]]:
    url, problems = ensure_endpoint(layout, settings)
    return SkahaClient(url=url, certificate=settings.certificate, http_timeout=settings.http_timeout), problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch Skaha worker sessions for idle HTCondor jobs.")
    parser.add_argument("--pool-dir", default=str(pool_dir_from_env()))
    parser.add_argument("--once", action="store_true", help="poll once, print the status and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    layout = PoolLayout(Path(args.pool_dir).resolve())
    settings = layout.load_settings()
    _setup_logging(layout, args.verbose)
    client, endpoint_problems = _build_client(layout, settings)
    scheduler = Scheduler(
        layout,
        settings,
        CondorPoller(layout.pool4, settings.default_image),
        client,
    )
    scheduler.endpoint_problems = endpoint_problems
    if args.once:
        status = scheduler.step()
        scheduler.executor.shutdown(wait=True)
        print(json.dumps(status, indent=2))
        return 0
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGQUIT):
        signal.signal(signum, lambda *_: scheduler.stop())
    scheduler.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
