"""``canfar-pool``: start, stop and inspect the pool."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from . import head
from .flavour import Flavour
from .layout import PoolLayout, Settings, pool_dir_from_env

__all__ = ["main"]


def _layout(args: argparse.Namespace) -> PoolLayout:
    return PoolLayout(Path(args.pool_dir).resolve())


def _client(layout: PoolLayout, settings: Settings | None = None):
    from .skaha import SkahaClient

    settings = settings or layout.load_settings()
    url, problems = head.ensure_endpoint(layout, settings)
    return SkahaClient(url=url, certificate=settings.certificate, http_timeout=settings.http_timeout), problems


def _cmd_probe(args: argparse.Namespace) -> int:
    from .probe import run_head

    layout = _layout(args)
    settings = layout.load_settings()
    image = args.image or settings.default_image
    if not image:
        print("canfar-pool: probe needs an image (pass --image or start the pool first)", file=sys.stderr)
        return 1
    port = args.port if args.port is not None else settings.port
    client, _ = _client(layout, settings)
    result = run_head(layout.root / "probe", image=image, port=port, client=client)
    print(json.dumps(result, indent=2))
    if result.get("worker_to_head_open"):
        print("worker -> head: open; the pool can use direct TCP")
        return 0
    print("worker -> head: NOT open; workers cannot reach a head in this session")
    return 1


def _cmd_start(args: argparse.Namespace) -> int:
    layout = _layout(args)
    settings = layout.load_settings() if layout.settings_file.exists() else Settings()
    settings.enable_image(args.image, args.max_workers)
    if args.port is not None:
        settings.port = args.port

    pid = head.master_pid(layout, settings) if layout.signing_key.exists() else None
    if pid is not None:
        # Head already up: only update image caps and rewrite configs on disk
        # for the next worker; the running schedd keeps its transform until
        # restart, but the scheduler reloads pool.json on the next poll.
        head.prepare(layout, settings)
        from .pools import register

        register(layout, settings, state="running_here")
        print(f"image enabled: {args.image} (max_workers={args.max_workers})")
        print(f"default image: {settings.default_image}")
        print(f"head already running (pid {pid}); scheduler will pick up the new cap")
        return 0

    head.prepare(layout, settings)
    ip, port = head.start(layout, settings, scheduler=not args.no_scheduler)
    print(f"head running at {ip}:{port}")
    print(f"default image: {settings.default_image} (max_workers={settings.images[settings.default_image]})")
    print(f"before submit:  eval \"$(canfar-pool env --pool-dir {layout.root})\"")
    return 0


def _cmd_restart(args: argparse.Namespace) -> int:
    """Restart the head after the submit container died (or the master exited).

    Spool and queued jobs on ``/arc`` are kept.  Workers that still hold the
    old head IP reconnect only if this session has the same address (same
    pod); otherwise they age out after the job lease and the scheduler
    launches replacements against the new ``head.addr``.
    """
    from .probe import local_ip

    layout = _layout(args)
    if not layout.settings_file.exists() or not layout.signing_key.exists():
        print(
            f"canfar-pool: no installed pool at {layout.root}; "
            "run `canfar-pool start IMAGE --max-workers N` first",
            file=sys.stderr,
        )
        return 1
    settings = layout.load_settings()
    if not settings.images or not settings.default_image:
        print("canfar-pool: pool has no enabled image; pass one to `start` first", file=sys.stderr)
        return 1

    pid = head.master_pid(layout, settings)
    if pid is not None:
        print(f"head already running in this session (pid {pid}) at {layout.read_head_addr()}")
        print(f"before submit:  eval \"$(canfar-pool env --pool-dir {layout.root})\"")
        return 0

    old_addr = layout.read_head_addr()
    new_ip = local_ip()
    ip_changed = old_addr is not None and old_addr[0] != new_ip

    ip, port = head.start(layout, settings, scheduler=not args.no_scheduler)
    print(f"head restarted at {ip}:{port}")
    if old_addr:
        print(f"previous head.addr was {old_addr[0]}:{old_addr[1]}")
    if ip_changed:
        print(
            "head IP changed: existing workers cannot reach this pod; "
            "running jobs will requeue after the job lease, then new workers start"
        )
    else:
        print("head IP unchanged: workers should reconnect within the job lease")
    print(f"before submit:  eval \"$(canfar-pool env --pool-dir {layout.root})\"")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    from .pools import list_pools

    records = list_pools(scan=args.scan, mine=args.mine)
    if args.json:
        print(json.dumps([r.to_dict() for r in records], indent=2))
        return 0
    if not records:
        print("no pools registered" + (" (try --scan)" if not args.scan else ""))
        return 0
    print(f"{'STATE':<14} {'USER':<12} {'POOL':<6} {'HEAD':<22} {'IMGS':<5} PATH")
    for record in records:
        head = record.head_addr or "-"
        print(
            f"{record.state:<14} {record.user:<12} {record.pool4:<6} {head:<22} "
            f"{len(record.images):<5} {record.path}"
        )
        if args.images and record.images:
            for image, cap in sorted(record.images.items()):
                mark = " (default)" if image == record.default_image else ""
                print(f"{'':14}   image {image}  max_workers={cap}{mark}")
    return 0


def _pool_sessions(layout: PoolLayout) -> list[dict[str, Any]]:
    settings = layout.load_settings()
    client, _ = _client(layout, settings)
    return [s for s in client.list_headless() if str(s.get("name", "")).startswith(layout.session_prefix)]


def _cmd_stop(args: argparse.Namespace) -> int:
    layout = _layout(args)
    was_running = head.stop(layout)
    print("head stopped" if was_running else "no head running in this session")
    if args.workers:
        ids = [str(s["id"]) for s in _pool_sessions(layout)]
        if ids:
            client, _ = _client(layout)
            client.destroy(ids)
        print(f"deleted {len(ids)} worker session(s)")
    return 0


def _cmd_launch(args: argparse.Namespace) -> int:
    from .launcher import Launcher

    layout = _layout(args)
    settings = layout.load_settings()
    if layout.read_head_addr() is None:
        print(f"no head address in {layout.head_addr}; run `canfar-pool start` first", file=sys.stderr)
        return 1
    image = args.image or settings.default_image
    if not image:
        print("canfar-pool: launch needs an image", file=sys.stderr)
        return 1
    if image not in settings.images:
        print(
            f"canfar-pool: image {image!r} is not enabled; "
            f"run `canfar-pool start {image} --max-workers N` first",
            file=sys.stderr,
        )
        return 1
    client, _ = _client(layout, settings)
    launcher = Launcher(layout, settings, client)
    base, ids = launcher.launch(image, Flavour(args.cores, args.ram), args.count)
    print(f"created {len(ids)} session(s) with base {base}: {' '.join(ids)}")
    return 0


def _age(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f}m"
    if seconds < 172800:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _cmd_status(args: argparse.Namespace) -> int:
    from .auth import certificate_expiry

    layout = _layout(args)
    settings = layout.load_settings()
    now = time.time()
    problems = 0

    addr = layout.read_head_addr()
    pid = head.master_pid(layout, settings)
    print(f"pool      {layout.pool4} in {layout.root}")
    print(f"head      {addr[0]}:{addr[1]}" if addr else "head      no address recorded")
    if pid is None:
        print("master    not running in this session")
        problems += 1
    else:
        print(f"master    running (pid {pid})")

    print(f"default   {settings.default_image or '(none)'}")
    for image, cap in sorted(settings.images.items()):
        print(f"image     {image}  max_workers={cap}")

    expiry = certificate_expiry(settings.certificate)
    if expiry is None:
        print(f"skaha     no certificate at {settings.certificate}")
        problems += 1
    else:
        left = expiry.timestamp() - now
        if left <= 0:
            print(f"skaha     certificate EXPIRED {_age(-left)} ago")
            problems += 1
        else:
            print(f"skaha     certificate valid for {_age(left)}")

    endpoint = layout.load_endpoint()
    print(f"endpoint  {endpoint or '(not resolved yet)'}")

    if pid is not None:
        try:
            slots = head.run_tool(
                layout,
                "condor_status",
                "-af",
                "CanfarFlavour",
                "CanfarImage",
                "State",
                "Activity",
                settings=settings,
                check=False,
            )
        except head.PoolError as exc:
            print(f"slots     {exc}")
            problems += 1
            slots = None
        if slots is not None:
            if slots.returncode != 0:
                print(f"slots     condor_status failed: {slots.stderr.strip()}")
                problems += 1
            else:
                counts = Counter(tuple(line.split(None, 3)) for line in slots.stdout.splitlines() if line.strip())
                print(f"slots     {sum(counts.values())}")
                for parts, n in sorted(counts.items()):
                    flavour, image, state, activity = (parts + ("", "", "", ""))[:4]
                    print(f"            {flavour:<10} {state}/{activity:<10} {n}  {image}")
        try:
            jobs = head.run_tool(
                layout, "condor_q", "-allusers", "-af", "JobUniverse", "JobStatus", settings=settings, check=False
            )
        except head.PoolError as exc:
            print(f"jobs      {exc}")
            problems += 1
            jobs = None
        if jobs is not None:
            if jobs.returncode != 0:
                print(f"jobs      condor_q failed: {jobs.stderr.strip()}")
                problems += 1
            else:
                names = {"1": "idle", "2": "running", "5": "held"}
                payload: Counter[str] = Counter()
                dags = 0
                for line in jobs.stdout.splitlines():
                    universe, status = line.split()[:2]
                    if universe == "7":
                        dags += 1
                    else:
                        payload[names.get(status, f"status{status}")] += 1
                summary = ", ".join(f"{n} {k}" for k, n in sorted(payload.items())) or "none"
                print(f"jobs      {summary}; {dags} DAGMan")

    try:
        daemons = next(
            line for line in layout.head_config.read_text().splitlines() if line.startswith("DAEMON_LIST")
        )
    except (OSError, StopIteration):
        daemons = ""
    scheduled = "CANFAR_POOL_SCHEDULER" in daemons
    try:
        status = json.loads(layout.status_file.read_text())
    except (OSError, ValueError):
        if scheduled and pid is not None:
            print(f"scheduler has not polled yet; if this persists see {layout.head_log}/MasterLog")
            problems += 1
        else:
            print("scheduler not running (workers are launched by hand)")
    else:
        age = now - float(status.get("time", 0))
        stale = age > 5 * settings.poll_interval
        print(f"scheduler last poll {_age(age)} ago{'  (STALE: is it running?)' if stale else ''}")
        if stale and pid is not None and scheduled:
            problems += 1
        for image, row in sorted(status.get("images", {}).items()):
            print(
                f"            image {image}: sessions={row.get('sessions', 0)}/"
                f"{row.get('max_workers', '?')} launched={row.get('launched', 0)}"
            )
        for name, row in sorted(status.get("demands", status.get("flavours", {})).items()):
            print(
                f"            {name}: idle={row['idle']} unclaimed={row['unclaimed']} "
                f"slots={row['slots']} starting={row['starting']} in_flight={row['in_flight']}"
            )
        print(f"            sessions={status.get('sessions', 0)}/{settings.max_workers}")
        for message in status.get("problems", []):
            print(f"            PROBLEM: {message}")
            problems += 1

    if args.sessions:
        sessions = _pool_sessions(layout)
        by_status = Counter(str(s.get("status")) for s in sessions)
        print("sessions  " + (", ".join(f"{n} {k}" for k, n in sorted(by_status.items())) or "none"))
    return 1 if problems else 0


def _cmd_env(args: argparse.Namespace) -> int:
    layout = _layout(args)
    settings = layout.load_settings()
    if not layout.env_file.exists():
        from .condor_config import render_env

        print(render_env(layout, settings), end="")
        return 0
    print(layout.env_file.read_text(), end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="canfar-pool",
        description="An HTCondor pool whose execute nodes are Skaha headless sessions.",
    )
    parser.add_argument(
        "--pool-dir",
        default=str(pool_dir_from_env()),
        help="pool directory on /arc (default: $CANFAR_POOL_DIR or %(default)s)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="enable an image and start the head if it is not running")
    start.add_argument("image", help="container image for worker sessions / default CanfarImage")
    start.add_argument(
        "--max-workers",
        type=int,
        required=True,
        help="most worker sessions of this image at once",
    )
    start.add_argument("--port", type=int, default=None, help="shared port of the head (default: 9618)")
    start.add_argument("--no-scheduler", action="store_true", help="do not launch workers automatically")
    start.set_defaults(func=_cmd_start)

    restart = sub.add_parser(
        "restart",
        help="restart the head in this session after the previous container died (keeps spool)",
    )
    restart.add_argument("--no-scheduler", action="store_true", help="do not launch workers automatically")
    restart.set_defaults(func=_cmd_restart)

    list_p = sub.add_parser("list", help="list known canfar-pool directories")
    list_p.add_argument("--scan", action="store_true", help="also search /arc/home/*/canfar-pool*")
    list_p.add_argument("--mine", action="store_true", help="only pools owned by the current user")
    list_p.add_argument("--images", action="store_true", help="print each pool's enabled images")
    list_p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    list_p.set_defaults(func=_cmd_list)

    stop = sub.add_parser("stop", help="stop the head; queued jobs are kept")
    stop.add_argument("--workers", action="store_true", help="also delete the pool's worker sessions")
    stop.set_defaults(func=_cmd_stop)

    status = sub.add_parser("status", help="show head, images, slots, jobs and the scheduler's last poll")
    status.add_argument("--sessions", action="store_true", help="also ask Skaha for the worker sessions")
    status.set_defaults(func=_cmd_status)

    probe = sub.add_parser("probe", help="test TCP between this session and a headless session")
    probe.add_argument("--image", help="image for the probe worker (default: pool default_image)")
    probe.add_argument(
        "--port",
        type=int,
        default=None,
        help="listen port on the head (default: pool port; a free port is chosen if busy)",
    )
    probe.set_defaults(func=_cmd_probe)

    launch = sub.add_parser("launch", help="launch workers by hand")
    launch.add_argument("--image", help="image (default: pool default_image)")
    launch.add_argument("--cores", type=int, default=1)
    launch.add_argument("--ram", type=int, default=4, help="GB")
    launch.add_argument("-n", "--count", type=int, default=1)
    launch.set_defaults(func=_cmd_launch)

    env = sub.add_parser("env", help="print the shell lines to eval before submitting")
    env.set_defaults(func=_cmd_env)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("canfar").setLevel(logging.WARNING)
    try:
        return int(args.func(args))
    except head.PoolError as exc:
        print(f"canfar-pool: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
