"""Multi-tenant scheduler for the shared canfar-condor server.

Polls the shared schedd, groups idle demand by ``(Owner, image, flavour)``,
auto-enables images, launches via each owner's registered ``cadcproxy.pem``,
and holds idle jobs when that certificate is missing or expired.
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
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from heapq import heappop, heappush
from pathlib import Path
from typing import Any

from .flavour import Flavour
from .image import slug
from .launcher import Launcher
from .layout import PoolLayout, Settings, pool_dir_from_env
from .poller import OwnedDemand, CondorPoller, PoolState, Slot, hold_owner_idle_jobs
from .priorities import effective_priorities, priority_of
from .retirement import load_requests, request_retirement
from .skaha import SessionClient, SkahaClient
from .token_store import RegisteredCredential, TokenStore

__all__ = ["Scheduler", "main"]

_LOG = logging.getLogger(__name__)
_ALIVE = ("Pending", "Running")
_LISTING_GRACE = 120.0
_CERT_WARN = 24 * 3600.0


@dataclass(frozen=True)
class _Session:
    id: str
    name: str
    status: str
    owner: str
    demand: OwnedDemand | None


@dataclass(frozen=True)
class _Accepted:
    demand: OwnedDemand
    at: float


def _assign_workers(
    needs: Counter[OwnedDemand],
    image_room: Counter[tuple[str, str]],
    owner_load: Counter[str],
    priorities: dict[str, float],
    room: int | None,
) -> Counter[OwnedDemand]:
    """Assign open capacity, accounting for each owner's share after each assignment."""
    if room == 0:
        return Counter()
    by_owner = defaultdict(deque)
    for demand in sorted(needs):
        if needs[demand] > 0:
            by_owner[demand.owner].append(demand)
    queue: list[tuple[float, int, str]] = []

    def enqueue(owner: str) -> None:
        count = owner_load[owner]
        heappush(queue, (priority_of(owner, priorities) * (count + 1), count, owner))

    for owner in by_owner:
        enqueue(owner)
    assigned: Counter[OwnedDemand] = Counter()
    while queue and (room is None or room > 0):
        _, _, owner = heappop(queue)
        waiting = by_owner[owner]
        while waiting:
            demand = waiting[0]
            pair = (owner, demand.image)
            count = min(needs[demand], image_room[pair])
            if count <= 0:
                waiting.popleft()
                continue
            if room is not None:
                count = 1
                room -= count
            assigned[demand] += count
            needs[demand] -= count
            image_room[pair] -= count
            owner_load[owner] += count
            enqueue(owner)
            break
    return assigned


class Scheduler:
    """Keep enough per-owner worker sessions for idle jobs on the shared schedd."""

    def __init__(
        self,
        layout: PoolLayout,
        settings: Settings,
        poller: CondorPoller,
        token_store: TokenStore,
        skaha_url: str,
        executor: Executor | None = None,
        clock: Callable[[], float] = time.time,
        client_factory: Callable[[Path, str], SessionClient] | None = None,
        hold_jobs: Callable[[str, str], int] | None = None,
        mint_condor_token: Callable[[str], Path] | None = None,
        priorities_fn: Callable[[], dict[str, float]] | None = None,
    ) -> None:
        self.layout = layout
        self.settings = settings
        self.poller = poller
        self.token_store = token_store
        self.skaha_url = skaha_url
        self.executor = executor or ThreadPoolExecutor(
            max_workers=settings.create_concurrency, thread_name_prefix="canfar-shared-create"
        )
        self.clock = clock
        self.client_factory = client_factory or self._default_client
        self.hold_jobs = hold_jobs or hold_owner_idle_jobs
        self.mint_condor_token = mint_condor_token or self._mint_condor_token
        self.priorities_fn = priorities_fn or effective_priorities
        self._lock = threading.Lock()
        self._in_flight: Counter[OwnedDemand] = Counter()
        self._accepted: dict[str, _Accepted] = {}
        self._cooldown: dict[OwnedDemand, float] = {}
        self._create_errors: dict[OwnedDemand, str] = {}
        self._held_owners: set[str] = set()
        self._session_inventory: dict[str, dict[str, _Session]] = {}
        self._stop = threading.Event()
        self._settings_mtime = layout.settings_mtime()
        self.launched_total = 0
        self.drained_total = 0
        self.endpoint_problems: list[str] = []

    def _default_client(self, certificate: Path, _owner: str) -> SessionClient:
        return SkahaClient(
            url=self.skaha_url, certificate=certificate, http_timeout=self.settings.http_timeout
        )

    def _mint_condor_token(self, user: str) -> Path:
        """Mint ``user@domain`` only — identity is the registration directory name."""
        from .ops import mint_user_condor_token

        return mint_user_condor_token(self.layout, self.settings, user)

    def _mint_pending_condor_tokens(self) -> tuple[list[str], list[str], list[str]]:
        """Create Condor IDTOKENS for registrations that have a certificate only.

        Returns ``(minted, still_pending, problems)``.  Listing/mint errors are
        returned as problems instead of aborting the whole scheduler step
        (Python 3.13 ``Path.is_file`` re-raises ``EACCES`` on peer PEMs).
        """
        minted: list[str] = []
        problems: list[str] = []
        try:
            pending = self.token_store.users_needing_condor_token()
        except OSError as exc:
            _LOG.error("cannot list users needing Condor IDTOKEN: %s", exc)
            return [], [], [f"cannot list pending Condor mints: {exc}"]
        for user in pending:
            try:
                path = self.mint_condor_token(user)
                _LOG.info("minted Condor IDTOKEN for %s at %s", user, path)
                minted.append(user)
            except Exception as exc:  # noqa: BLE001
                _LOG.error("cannot mint Condor IDTOKEN for %s: %s", user, exc)
                problems.append(f"{user}: cannot mint Condor IDTOKEN: {exc}")
        still = [u for u in pending if u not in minted]
        return minted, still, problems

    def _reload_settings(self) -> None:
        mtime = self.layout.settings_mtime()
        if mtime == self._settings_mtime:
            return
        try:
            self.settings = self.layout.load_settings()
        except (OSError, ValueError) as exc:
            _LOG.error("cannot reload server settings: %s", exc)
            return
        self._settings_mtime = mtime

    def _credential_for(self, owner: str) -> RegisteredCredential | None:
        return self.token_store.get(owner)

    def _ensure_image(self, owner: str, image: str) -> int:
        caps = self.layout.load_user_caps(owner)
        if image in caps:
            return caps[image]
        cap = self.settings.default_max_workers
        self.layout.enable_user_image(owner, image, cap)
        _LOG.info("auto-enabled image %s for %s (max_workers=%d)", image, owner, cap)
        return cap

    def step(self) -> dict[str, Any]:
        self._reload_settings()
        now = self.clock()
        problems = list(self.endpoint_problems)
        minted, pending_mint, mint_problems = self._mint_pending_condor_tokens()
        problems.extend(mint_problems)

        try:
            state = self.poller.poll()
        except Exception as exc:  # noqa: BLE001
            _LOG.error("cannot read shared schedd: %s", exc)
            problems.append(f"cannot read the HTCondor pool: {exc}")
            return self._write_status(
                now, {}, 0, problems, minted=minted, pending_mint=pending_mint
            )

        # Collect owners that need work.
        owners = {d.owner for d in state.idle}
        fresh_owners: set[str] = set()
        for owner in owners | set(self.token_store.list_users()):
            cred = self._credential_for(owner)
            if cred is None or cred.expired:
                msg = (
                    f"CADC certificate expired; re-register with `canfar-pool register`"
                    if cred is not None
                    else "no registered certificate; run `canfar-pool register`"
                 )
                if owner in owners:
                    problems.append(f"{owner}: {msg}")
                    if self.settings.hold_on_expired_token and owner not in self._held_owners:
                        try:
                            n = self.hold_jobs(owner, msg)
                            _LOG.warning("held %d idle job(s) for %s: %s", n, owner, msg)
                            self._held_owners.add(owner)
                        except Exception as exc:  # noqa: BLE001
                            problems.append(f"{owner}: cannot hold jobs: {exc}")
                continue
            self._held_owners.discard(owner)
            left = cred.seconds_left(now)
            if left < _CERT_WARN:
                problems.append(f"{owner}: CADC certificate expires in {left / 3600:.1f} h")
            try:
                client = self.client_factory(cred.certificate, owner)
                self._session_inventory[owner] = self._list_sessions(client, owner)
                fresh_owners.add(owner)
            except Exception as exc:  # noqa: BLE001
                _LOG.error("cannot list sessions for %s: %s", owner, exc)
                problems.append(f"{owner}: cannot list Skaha sessions: {exc}")
        with self._lock:
            for sid in list(self._accepted):
                owner = self._accepted[sid].demand.owner
                bag = self._session_inventory.get(owner, {})
                if sid in bag or now - self._accepted[sid].at > _LISTING_GRACE:
                    del self._accepted[sid]
            accepted = dict(self._accepted)
            in_flight = Counter(self._in_flight)
            for demand in [d for d, until in self._cooldown.items() if until <= now]:
                del self._cooldown[demand]
                self._create_errors.pop(demand, None)
            cooling = dict(self._cooldown)
            problems += [f"{d.key}: {msg}" for d, msg in sorted(self._create_errors.items())]

        all_sessions = {
            sid: session for bag in self._session_inventory.values() for sid, session in bag.items()
        }
        requests, can_retire = self._retirement_requests(all_sessions, state, fresh_owners, problems)
        by_image: Counter[tuple[str, str]] = Counter()
        by_owner: Counter[str] = Counter()
        starting: Counter[OwnedDemand] = Counter()
        unregistered: Counter[OwnedDemand] = Counter()
        slots: Counter[OwnedDemand] = Counter()
        available: Counter[OwnedDemand] = Counter()
        unclaimed: Counter[OwnedDemand] = Counter()
        retiring: Counter[OwnedDemand] = Counter()

        def count_worker(demand: OwnedDemand) -> None:
            by_image[demand.owner, demand.image] += 1
            by_owner[demand.owner] += 1

        slot_ids = {slot.session_id for slot in state.slots if slot.session_id}
        slot_names = {slot.worker for slot in state.slots if slot.worker}
        listed_names = {session.name for session in all_sessions.values()}
        for session in all_sessions.values():
            demand = session.demand
            if demand is None:
                by_owner[session.owner] += 1
                continue
            count_worker(demand)
            if session.id in requests:
                retiring[demand] += 1
            elif session.id not in slot_ids and session.name not in slot_names:
                starting[demand] += 1
                if session.status == "Running":
                    unregistered[demand] += 1
        for sid, entry in accepted.items():
            count_worker(entry.demand)
            if sid not in slot_ids:
                starting[entry.demand] += 1
        for demand, count in in_flight.items():
            by_image[demand.owner, demand.image] += count
            by_owner[demand.owner] += count

        candidates: list[tuple[Slot, OwnedDemand]] = []
        for slot in state.slots:
            owner = state.slot_owners.get(slot.name, "")
            if not owner or slot.demand is None or slot.session_id in requests:
                continue
            demand = OwnedDemand(owner, slot.demand.image, slot.demand.flavour)
            slots[demand] += 1
            if slot.available:
                available[demand] += 1
            if slot.unclaimed:
                unclaimed[demand] += 1
            if (
                slot.session_id not in all_sessions
                and slot.session_id not in accepted
                and slot.worker not in listed_names
            ):
                count_worker(demand)
            session = all_sessions.get(slot.session_id)
            if (
                can_retire
                and slot.retirement_supported
                and session is not None
                and session.status == "Running"
                and session.owner == owner
                and session.name == slot.worker
                and session.demand == demand
                and owner in fresh_owners
            ):
                candidates.append((slot, demand))

        total = sum(by_owner.values())
        pool_limit = max(0, self.settings.max_pool_workers)
        open_slots = max(0, pool_limit - total) if pool_limit else None
        caps: dict[tuple[str, str], int] = {}
        needs: Counter[OwnedDemand] = Counter()
        image_room: Counter[tuple[str, str]] = Counter()
        for demand, idle in state.idle.items():
            need = idle - available[demand] - starting[demand] - in_flight[demand]
            if need <= 0 or demand in cooling or demand.owner not in fresh_owners:
                continue
            if not demand.flavour.flexible and (
                demand.flavour.cores > self.settings.max_cores
                or demand.flavour.ram_gb > self.settings.max_ram_gb
            ):
                problems.append(
                    f"{demand.key}: {idle} idle job(s) exceed the configured maximum worker flavour"
                )
                continue
            pair = (demand.owner, demand.image)
            if pair not in caps:
                caps[pair] = self._ensure_image(*pair)
            image_room[pair] = max(0, caps[pair] - by_image[pair])
            if image_room[pair] > 0:
                needs[demand] = min(need, self.settings.max_new_per_cycle)

        priorities = self.priorities_fn() if pool_limit and needs else {}
        owner_load = by_owner.copy()
        active_requests = {sid for sid in requests if sid in all_sessions}
        for sid in active_requests:
            owner_load[all_sessions[sid].owner] -= 1
        launches = _assign_workers(needs, image_room, owner_load, priorities, open_slots)
        launch_count = sum(launches.values())

        new_requests: dict[str, str] = {}
        if candidates and self.settings.soft_drain:
            new_requests = self._retire_workers(
                candidates, state, needs, image_room, owner_load, priorities, caps, by_image,
                total + launch_count - len(active_requests), pool_limit, retiring, problems,
            )
            for slot, demand in candidates:
                if slot.session_id in new_requests:
                    slots[demand] -= 1
                    unclaimed[demand] -= int(slot.unclaimed)

        for demand, count in launches.items():
            self._launch(demand, count)
        rows = {
            demand.key: {
                "idle": state.idle[demand],
                "slots": slots[demand],
                "unclaimed": unclaimed[demand],
                "starting": starting[demand],
                "unregistered": unregistered[demand],
                "in_flight": in_flight[demand],
                "retiring": retiring[demand],
                "launched": launches[demand],
            }
            for demand in set(state.idle) | set(starting) | set(slots) | set(in_flight) | set(retiring)
        }
        return self._write_status(
            now,
            rows,
            total + launch_count,
            problems,
            state,
            minted=minted,
            pending_mint=pending_mint,
            drained=len(new_requests),
            drain_reasons=list(new_requests.values()),
        )

    def _list_sessions(self, client: SessionClient, owner: str) -> dict[str, _Session]:
        prefix = self.layout.session_prefix(owner)
        out: dict[str, _Session] = {}
        for raw in client.list_headless():
            sid = str(raw.get("id") or raw.get("sessionId") or "")
            name = str(raw.get("name") or "")
            status = str(raw.get("status") or "")
            if not sid or not name.startswith(prefix):
                continue
            if status not in _ALIVE:
                continue
            flavour = Flavour.in_session_name(name, prefix)
            image = self._image_from_name(owner, name)
            demand = OwnedDemand(owner, image, flavour) if image and flavour else None
            out[sid] = _Session(sid, name, status, owner, demand)
        return out

    def _retirement_requests(
        self,
        sessions: dict[str, _Session],
        state: PoolState,
        fresh_owners: set[str],
        problems: list[str],
    ) -> tuple[dict[str, str], bool]:
        try:
            directory = self.layout.retirement_dir
            requests = load_requests(directory)
            slot_ids = {slot.session_id for slot in state.slots}
            for sid, owner in list(requests.items()):
                if owner in fresh_owners and sid not in sessions and sid not in slot_ids:
                    (directory / sid).unlink(missing_ok=True)
                    del requests[sid]
            return requests, True
        except OSError as exc:
            problems.append(f"cannot read worker retirement requests: {exc}")
            return {}, False

    def _retire_workers(
        self,
        candidates: list[tuple[Slot, OwnedDemand]],
        state: PoolState,
        needs: Counter[OwnedDemand],
        image_room: Counter[tuple[str, str]],
        owner_load: Counter[str],
        priorities: dict[str, float],
        caps: dict[tuple[str, str], int],
        by_image: Counter[tuple[str, str]],
        future_occupancy: int,
        pool_limit: int,
        retiring: Counter[OwnedDemand],
        problems: list[str],
    ) -> dict[str, str]:
        """Request retirement, keeping the capacity occupied until Skaha confirms exit."""
        budget = max(0, self.settings.max_drain_per_cycle)
        reasons: dict[str, str] = {}
        requested: set[str] = set()
        excess = by_image.copy()
        for demand, count in retiring.items():
            excess[demand.owner, demand.image] -= count

        def retire(slot: Slot, demand: OwnedDemand, reason: str) -> bool:
            sid = slot.session_id
            requested.add(sid)
            try:
                request_retirement(self.layout.retirement_dir, sid, demand.owner)
            except (OSError, ValueError) as exc:
                problems.append(f"{demand.owner}: cannot request retirement of {slot.worker}: {exc}")
                return False
            retiring[demand] += 1
            owner_load[demand.owner] -= 1
            reasons[sid] = f"{reason} {demand.owner} {sid}"
            self.drained_total += 1
            _LOG.info("requested peaceful retirement for %s (%s)", slot.worker, reason)
            return True

        candidates.sort(key=lambda target: (not target[0].available, target[0].session_id))
        for slot, demand in candidates:
            if len(requested) >= budget:
                return reasons
            pair = (demand.owner, demand.image)
            if pair not in caps:
                caps[pair] = self._ensure_image(*pair)
            if excess[pair] > caps[pair] and retire(slot, demand, "cap"):
                excess[pair] -= 1
                future_occupancy -= 1
        if not pool_limit:
            return reasons

        # Existing retirements can satisfy waiting demand. Reserve those places
        # in the same order used when actual capacity becomes free.
        reserved = _assign_workers(
            needs, image_room, owner_load, priorities, max(0, pool_limit - future_occupancy)
        )
        future_occupancy += sum(reserved.values())
        while len(requested) < budget:
            waiting = [d for d, count in needs.items() if count > 0 and image_room[d.owner, d.image] > 0]
            if not waiting:
                break
            recipient = min(
                waiting,
                key=lambda d: (priority_of(d.owner, priorities) * (owner_load[d.owner] + 1), owner_load[d.owner], d),
            )
            score = priority_of(recipient.owner, priorities) * (owner_load[recipient.owner] + 1)
            victims = []
            for slot, demand in candidates:
                if demand.owner == recipient.owner or slot.session_id in requested:
                    continue
                surplus = state.idle[demand] == 0
                victim_score = priority_of(demand.owner, priorities) * owner_load[demand.owner]
                if surplus or victim_score > score:
                    victims.append((slot, demand, surplus, victim_score))
            if not victims:
                needs[recipient] = 0
                continue
            victim, demand, _, _ = min(
                victims, key=lambda v: (not v[0].available, not v[2], -v[3], v[0].session_id)
            )
            if not retire(victim, demand, "priority"):
                continue
            future_occupancy -= 1
            if future_occupancy < pool_limit:
                needs[recipient] -= 1
                image_room[recipient.owner, recipient.image] -= 1
                owner_load[recipient.owner] += 1
                future_occupancy += 1
        return reasons

    def _image_from_name(self, owner: str, name: str) -> str | None:
        prefix = self.layout.session_prefix(owner)
        if not name.startswith(prefix):
            return None
        rest = name[len(prefix) :]
        caps = self.layout.load_user_caps(owner)
        candidates = sorted(caps, key=lambda img: len(slug(img)), reverse=True)
        for image in candidates:
            tag = slug(image)
            if rest.startswith(tag + "-"):
                return image
        for image in candidates:
            digest = slug(image).rsplit("-", 1)[-1]
            if rest.startswith(digest + "-"):
                return image
        return None

    def _launch(self, demand: OwnedDemand, count: int) -> None:
        cred = self._credential_for(demand.owner)
        if cred is None or cred.expired:
            return
        with self._lock:
            self._in_flight[demand] += count

        def _run() -> None:
            try:
                client = self.client_factory(cred.certificate, demand.owner)
                launcher = Launcher(self.layout, self.settings, client, demand.owner)
                _base, ids = launcher.launch(demand.image, demand.flavour, count)
                with self._lock:
                    self.launched_total += len(ids)
                    for sid in ids:
                        self._accepted[sid] = _Accepted(demand, self.clock())
                    self._in_flight[demand] -= count
                    if self._in_flight[demand] <= 0:
                        del self._in_flight[demand]
            except Exception as exc:  # noqa: BLE001
                _LOG.error("launch failed for %s: %s", demand.key, exc)
                with self._lock:
                    self._in_flight[demand] -= count
                    if self._in_flight[demand] <= 0:
                        del self._in_flight[demand]
                    self._create_errors[demand] = str(exc)
                    self._cooldown[demand] = self.clock() + 60.0

        self.executor.submit(_run)

    def _write_status(
        self,
        now: float,
        rows: dict[str, dict[str, int]],
        sessions: int,
        problems: list[str],
        state: PoolState | None = None,
        minted: list[str] | None = None,
        pending_mint: list[str] | None = None,
        drained: int = 0,
        drain_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
        status = {
            "mode": "shared",
            "time": now,
            "sessions": sessions,
            "pool_limit": self.settings.max_pool_workers,
            "running_jobs": state.running if state else 0,
            "demands": rows,
            "problems": problems,
            "launched_total": self.launched_total,
            "drained": drained,
            "drained_total": self.drained_total,
            "drain_reasons": list(drain_reasons or []),
            "minted_condor": list(minted or []),
            "pending_condor_mint": list(pending_mint or []),
        }
        tmp = self.layout.status_file.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(status, indent=2) + "\n")
            tmp.replace(self.layout.status_file)
        except OSError as exc:
            _LOG.warning("cannot write status: %s", exc)
        return status

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001
                _LOG.exception("scheduler step failed")
            self._stop.wait(self.settings.poll_interval)

    def stop(self) -> None:
        self._stop.set()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="canfar-pool-scheduler")
    parser.add_argument(
        "--pool-dir",
        default=str(pool_dir_from_env()),
        help="pool directory ($CANFAR_POOL_DIR)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    layout = PoolLayout(Path(args.pool_dir).resolve())
    settings = layout.load_settings()
    # Condor master discards daemon stderr; log under the pool so mint failures
    # are visible without attaching to the process.
    log_path = layout.head_log / "CanfarPoolSchedulerLog"
    layout.head_log.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_path),
            logging.StreamHandler(),
        ],
        force=True,
    )
    from .head import ensure_endpoint

    url, problems = ensure_endpoint(layout, settings)
    poller = CondorPoller(default_image=settings.default_image)
    scheduler = Scheduler(
        layout,
        settings,
        poller,
        layout.token_store(settings),
        skaha_url=url,
    )
    scheduler.endpoint_problems = list(problems)

    def _stop(*_args: object) -> None:
        scheduler.stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    scheduler.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
