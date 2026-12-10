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
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .flavour import Flavour
from .image import slug
from .launcher import Launcher
from .layout import PoolLayout, Settings, pool_dir_from_env
from .poller import OwnedDemand, CondorPoller, PoolState, Slot, hold_owner_idle_jobs
from .priorities import effective_priorities, priority_of
from .skaha import SessionClient, SkahaClient
from .token_store import RegisteredCredential, TokenStore

__all__ = ["Scheduler", "main"]

_LOG = logging.getLogger(__name__)
_ALIVE = ("Pending", "Running")
_LISTING_GRACE = 120.0
_CERT_WARN = 24 * 3600.0
# Soft-drain sort: Pending first, then Unclaimed, then other non-Busy.
_RANK_PENDING = 0
_RANK_UNCLAIMED = 1
_RANK_IDLE = 2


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


@dataclass(frozen=True, order=True)
class _SoftTarget:
    """One Skaha session safe to destroy (no Busy job)."""

    rank: int
    owner: str
    image: str
    session_id: str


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
        sessions_by_owner: dict[str, dict[str, _Session]] = {}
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
                sessions_by_owner[owner] = self._list_sessions(client, owner)
            except Exception as exc:  # noqa: BLE001
                _LOG.error("cannot list sessions for %s: %s", owner, exc)
                problems.append(f"{owner}: cannot list Skaha sessions: {exc}")
        with self._lock:
            for sid in list(self._accepted):
                owner = self._accepted[sid].demand.owner
                bag = sessions_by_owner.get(owner, {})
                if sid in bag or now - self._accepted[sid].at > _LISTING_GRACE:
                    del self._accepted[sid]
            accepted = dict(self._accepted)
            in_flight = Counter(self._in_flight)
            for demand in [d for d, until in self._cooldown.items() if until <= now]:
                del self._cooldown[demand]
                self._create_errors.pop(demand, None)
            cooling = dict(self._cooldown)
            problems += [f"{d.key}: {msg}" for d, msg in sorted(self._create_errors.items())]

        rows: dict[str, dict[str, int]] = {}
        all_sessions = {sid: s for bag in sessions_by_owner.values() for sid, s in bag.items()}

        # Occupancy by (owner, image).
        by_owner_image: Counter[tuple[str, str]] = Counter()
        for session in all_sessions.values():
            if session.demand is not None:
                by_owner_image[session.owner, session.demand.image] += 1
        for entry in accepted.values():
            by_owner_image[entry.demand.owner, entry.demand.image] += 1
        for demand, count in in_flight.items():
            by_owner_image[demand.owner, demand.image] += count

        registered_ids = {slot.session_id for slot in state.slots if slot.session_id}
        registered_names = {slot.worker for slot in state.slots if slot.worker}

        starting: Counter[OwnedDemand] = Counter()
        for session in all_sessions.values():
            if session.demand is None:
                continue
            if session.id not in registered_ids and session.name not in registered_names:
                starting[session.demand] += 1
        for entry in accepted.values():
            starting[entry.demand] += 1

        unclaimed: Counter[OwnedDemand] = Counter()
        slots_c: Counter[OwnedDemand] = Counter()
        useful: Counter[OwnedDemand] = Counter()
        live_names = {s.name for s in all_sessions.values()}
        for slot in state.slots:
            owner = state.slot_owners.get(slot.name, "")
            if not owner or slot.demand is None:
                continue
            owned = OwnedDemand(owner, slot.demand.image, slot.demand.flavour)
            if slot.session_id not in all_sessions and slot.worker not in live_names:
                # Still count slots that belong to owners we could not list.
                pass
            slots_c[owned] += 1
            useful[owned] += 1
            if slot.unclaimed:
                unclaimed[owned] += 1

        drained = 0
        drain_reasons: list[str] = []
        drained_ids: set[str] = set()
        if self.settings.soft_drain:
            budget = max(0, int(self.settings.max_drain_per_cycle))
            n, reasons, ids = self._soft_drain_cap_overshoot(
                all_sessions, state, by_owner_image, budget
            )
            drained += n
            drain_reasons.extend(reasons)
            drained_ids.update(ids)
            budget -= n
            if budget > 0:
                n, reasons, ids = self._soft_drain_priority(
                    all_sessions, state, state.idle, useful, budget
                )
                drained += n
                drain_reasons.extend(reasons)
                drained_ids.update(ids)

            if drained:
                # Rebuild occupancy / starting after destroys for launch math.
                by_owner_image = Counter()
                for session in all_sessions.values():
                    if session.demand is not None:
                        by_owner_image[session.owner, session.demand.image] += 1
                for entry in accepted.values():
                    by_owner_image[entry.demand.owner, entry.demand.image] += 1
                for demand, count in in_flight.items():
                    by_owner_image[demand.owner, demand.image] += count
                registered_ids = {slot.session_id for slot in state.slots if slot.session_id}
                registered_names = {slot.worker for slot in state.slots if slot.worker}
                starting = Counter()
                for session in all_sessions.values():
                    if session.demand is None:
                        continue
                    if session.id not in registered_ids and session.name not in registered_names:
                        starting[session.demand] += 1
                for entry in accepted.values():
                    starting[entry.demand] += 1
                slots_c = Counter()
                unclaimed = Counter()
                for slot in state.slots:
                    if slot.session_id in drained_ids:
                        continue
                    owner = state.slot_owners.get(slot.name, "")
                    if not owner or slot.demand is None:
                        continue
                    owned = OwnedDemand(owner, slot.demand.image, slot.demand.flavour)
                    slots_c[owned] += 1
                    if slot.unclaimed:
                        unclaimed[owned] += 1

        demands = set(state.idle) | set(starting) | set(slots_c) | set(in_flight)
        for demand in sorted(demands):
            idle = state.idle[demand]
            need = idle - unclaimed[demand] - starting[demand] - in_flight[demand]
            launch = 0
            cred = self._credential_for(demand.owner)
            if need > 0 and cred is not None and not cred.expired:
                if not demand.flavour.flexible and (
                    demand.flavour.cores > self.settings.max_cores
                    or demand.flavour.ram_gb > self.settings.max_ram_gb
                ):
                    problems.append(
                        f"{idle} idle job(s) for {demand.owner} ask for {demand.flavour.name}, "
                        f"larger than c{self.settings.max_cores}-m{self.settings.max_ram_gb}"
                    )
                elif demand not in cooling:
                    cap = self._ensure_image(demand.owner, demand.image)
                    room = cap - by_owner_image[demand.owner, demand.image]
                    launch = max(0, min(need, room, self.settings.max_new_per_cycle))
            if launch:
                by_owner_image[demand.owner, demand.image] += launch
                self._launch(demand, launch)
            rows[demand.key] = {
                "idle": idle,
                "slots": slots_c[demand],
                "unclaimed": unclaimed[demand],
                "starting": starting[demand],
                "in_flight": in_flight[demand],
                "launched": launch,
            }

        total = len(all_sessions) + len(accepted) + sum(in_flight.values())
        return self._write_status(
            now,
            rows,
            total,
            problems,
            state,
            minted=minted,
            pending_mint=pending_mint,
            drained=drained,
            drain_reasons=drain_reasons,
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

    def _busy_session_ids(self, state: PoolState) -> set[str]:
        return {slot.session_id for slot in state.slots if slot.session_id and slot.busy}

    def _slot_by_session(self, state: PoolState) -> dict[str, Slot]:
        out: dict[str, Slot] = {}
        for slot in state.slots:
            if slot.session_id and slot.session_id not in out:
                out[slot.session_id] = slot
        return out

    def _soft_targets(
        self,
        all_sessions: dict[str, _Session],
        state: PoolState,
        *,
        owner: str | None = None,
        image: str | None = None,
    ) -> list[_SoftTarget]:
        """Sessions safe to destroy, Pending before Unclaimed before Claimed/Idle."""
        busy = self._busy_session_ids(state)
        by_slot = self._slot_by_session(state)
        targets: list[_SoftTarget] = []
        for session in all_sessions.values():
            if owner is not None and session.owner != owner:
                continue
            img = session.demand.image if session.demand else ""
            if image is not None and img != image:
                continue
            if not img:
                continue
            if session.id in busy:
                continue
            slot = by_slot.get(session.id)
            if session.status == "Pending" or slot is None:
                rank = _RANK_PENDING
            elif slot.unclaimed:
                rank = _RANK_UNCLAIMED
            elif slot.soft:
                rank = _RANK_IDLE
            else:
                continue
            targets.append(_SoftTarget(rank, session.owner, img, session.id))
        return sorted(targets)

    def _destroy_soft(
        self,
        all_sessions: dict[str, _Session],
        targets: list[_SoftTarget],
        reason: str,
        budget: int,
    ) -> tuple[int, list[str], set[str]]:
        """Destroy up to ``budget`` soft targets; mutate ``all_sessions``."""
        if budget <= 0 or not targets:
            return 0, [], set()
        by_owner: dict[str, list[str]] = {}
        chosen: list[_SoftTarget] = []
        for target in targets:
            if len(chosen) >= budget:
                break
            if target.session_id not in all_sessions:
                continue
            chosen.append(target)
            by_owner.setdefault(target.owner, []).append(target.session_id)
        destroyed_ids: set[str] = set()
        reasons: list[str] = []
        for owner, ids in by_owner.items():
            cred = self._credential_for(owner)
            if cred is None or cred.expired:
                _LOG.warning("soft drain skip %s: no usable certificate", owner)
                continue
            try:
                client = self.client_factory(cred.certificate, owner)
                client.destroy(ids)
            except Exception as exc:  # noqa: BLE001
                _LOG.error("soft drain destroy failed for %s: %s", owner, exc)
                continue
            for sid in ids:
                all_sessions.pop(sid, None)
                destroyed_ids.add(sid)
                reasons.append(f"{reason} {owner} {sid}")
            self.drained_total += len(ids)
            _LOG.info("soft drain %s: destroyed %d session(s) for %s", reason, len(ids), owner)
        return len(destroyed_ids), reasons, destroyed_ids

    def _soft_drain_cap_overshoot(
        self,
        all_sessions: dict[str, _Session],
        state: PoolState,
        by_owner_image: Counter[tuple[str, str]],
        budget: int,
    ) -> tuple[int, list[str], set[str]]:
        """Destroy soft sessions until each (owner, image) occupancy <= cap."""
        if budget <= 0:
            return 0, [], set()
        pairs = sorted({(s.owner, s.demand.image) for s in all_sessions.values() if s.demand})
        total = 0
        reasons: list[str] = []
        ids: set[str] = set()
        for owner, image in pairs:
            if budget <= 0:
                break
            cap = self._ensure_image(owner, image)
            over = by_owner_image[owner, image] - cap
            if over <= 0:
                continue
            targets = self._soft_targets(all_sessions, state, owner=owner, image=image)
            n, r, destroyed = self._destroy_soft(
                all_sessions, targets, "cap", min(budget, over)
            )
            by_owner_image[owner, image] -= n
            total += n
            reasons.extend(r)
            ids.update(destroyed)
            budget -= n
        return total, reasons, ids

    def _soft_drain_priority(
        self,
        all_sessions: dict[str, _Session],
        state: PoolState,
        idle: Counter[OwnedDemand],
        useful: Counter[OwnedDemand],
        budget: int,
    ) -> tuple[int, list[str], set[str]]:
        """Drain soft sessions from worse-priority owners while better ones have shortfall."""
        if budget <= 0:
            return 0, [], set()
        try:
            priorities = self.priorities_fn()
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("priority soft drain skipped: %s", exc)
            return 0, [], set()

        shortfall_by_owner: Counter[str] = Counter()
        for demand, count in idle.items():
            shortfall_by_owner[demand.owner] += max(0, count - useful[demand])
        helpers = {o for o, s in shortfall_by_owner.items() if s > 0}
        if not helpers:
            return 0, [], set()

        best_helper_prio = min(priority_of(o, priorities) for o in helpers)
        soft_owners = {s.owner for s in all_sessions.values()}
        victims = sorted(
            (
                o
                for o in soft_owners
                if priority_of(o, priorities) > best_helper_prio
                and any(
                    t.owner == o
                    for t in self._soft_targets(all_sessions, state, owner=o)
                )
            ),
            key=lambda o: (-priority_of(o, priorities), o),
        )
        total = 0
        reasons: list[str] = []
        ids: set[str] = set()
        remaining_shortfall = sum(shortfall_by_owner[o] for o in helpers)
        for owner in victims:
            if budget <= 0 or remaining_shortfall <= 0:
                break
            # Only drain while this victim is worse than some helper that still needs room.
            helpers_beating = [
                h
                for h in helpers
                if shortfall_by_owner[h] > 0
                and priority_of(h, priorities) < priority_of(owner, priorities)
            ]
            if not helpers_beating:
                continue
            want = min(
                budget,
                remaining_shortfall,
                sum(shortfall_by_owner[h] for h in helpers_beating),
            )
            targets = self._soft_targets(all_sessions, state, owner=owner)
            n, r, destroyed = self._destroy_soft(all_sessions, targets, "priority", want)
            total += n
            reasons.extend(r)
            ids.update(destroyed)
            budget -= n
            remaining_shortfall -= n
            # Reduce helper shortfalls (accounting only; next poll recomputes).
            left = n
            for h in sorted(helpers_beating, key=lambda x: priority_of(x, priorities)):
                if left <= 0:
                    break
                take = min(left, shortfall_by_owner[h])
                shortfall_by_owner[h] -= take
                left -= take
        return total, reasons, ids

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
