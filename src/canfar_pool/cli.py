"""``canfar-pool``: init, start, stop, register, and inspect the pool."""

from __future__ import annotations

import argparse
import getpass
import grp
import json
import logging
import os
import sys
import time
from pathlib import Path

from . import head, ops
from .auth import certificate_expiry, default_certificate
from .layout import PoolLayout, Settings, pool_dir_from_env
from .token_store import TokenStoreError

__all__ = ["main"]


def _layout(args: argparse.Namespace) -> PoolLayout:
    return PoolLayout(Path(args.pool_dir).resolve())


def _settings_path_exists(layout: PoolLayout) -> bool:
    return layout.settings_file.exists() or layout.legacy_settings_file.exists()


def _in_group(name: str) -> bool:
    """True if the current process holds supplemental group ``name``."""
    try:
        gid = grp.getgrnam(name).gr_gid
    except KeyError:
        return False
    return gid in os.getgroups()


def _is_ops(settings: Settings | None) -> bool:
    """Ops may scan every registration; submitters must not."""
    if settings is None:
        return False
    return _in_group(settings.ops_group)


def _cmd_init(args: argparse.Namespace) -> int:
    layout = _layout(args)
    settings = layout.load_settings() if _settings_path_exists(layout) else Settings()
    if args.port is not None:
        settings.port = args.port
    ops.prepare(layout, settings)
    print(f"pool prepared at {layout.root}")
    print(f"domain {settings.domain}; service identity {settings.identity}")
    print("next: canfar-pool start")
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    layout = _layout(args)
    settings = layout.load_settings() if _settings_path_exists(layout) else Settings()
    if args.port is not None:
        settings.port = args.port
    pid = ops.master_pid(layout) if layout.signing_key.exists() else None
    if pid is not None:
        print(f"head already running (pid {pid}) at {layout.read_head_addr()}")
        return 0
    ops.prepare(layout, settings)
    ip, port = ops.start(layout, settings, scheduler=not args.no_scheduler)
    print(f"head running at {ip}:{port}")
    print("users: canfar-pool register   # copies ~/.ssl/cadcproxy.pem")
    print(f'submit: eval "$(canfar-pool env --pool-dir {layout.root})"')
    return 0


def _cmd_restart(args: argparse.Namespace) -> int:
    from .probe import local_ip

    layout = _layout(args)
    if not _settings_path_exists(layout) or not layout.signing_key.exists():
        print(
            f"canfar-pool: no installed pool at {layout.root}; run `canfar-pool init` first",
            file=sys.stderr,
        )
        return 1
    settings = layout.load_settings()

    pid = ops.master_pid(layout)
    if pid is not None:
        print(f"head already running in this session (pid {pid}) at {layout.read_head_addr()}")
        print(f'submit: eval "$(canfar-pool env --pool-dir {layout.root})"')
        return 0

    old_addr = layout.read_head_addr()
    new_ip = local_ip()
    ip_changed = old_addr is not None and old_addr[0] != new_ip

    ip, port = ops.restart(layout, settings, scheduler=not args.no_scheduler)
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
    print(f'submit: eval "$(canfar-pool env --pool-dir {layout.root})"')
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    layout = _layout(args)
    print(f"pool      {layout.root}", flush=True)
    if ops.stop(layout):
        print("head stopped")
    else:
        print("head was not running")
    return 0


def _age(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f}m"
    if seconds < 172800:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _parse_demand_key(key: str) -> tuple[str, str, str] | None:
    """Split ``owner image flavour`` (image may contain no spaces today)."""
    parts = key.split()
    if len(parts) < 3:
        return None
    return parts[0], " ".join(parts[1:-1]), parts[-1]


def _owner_demand_rows(demands: dict[str, dict], owner: str) -> list[tuple[str, str, str, dict]]:
    """Return ``(key, image, flavour, row)`` for one owner's demand lines."""
    out: list[tuple[str, str, str, dict]] = []
    for key, row in sorted(demands.items()):
        parsed = _parse_demand_key(key)
        if parsed is None or parsed[0] != owner:
            continue
        _owner, image, flavour = parsed
        out.append((key, image, flavour, row if isinstance(row, dict) else {}))
    return out


def _submitter_hints(
    *,
    has_token: bool,
    proxy_ok: bool,
    rows: list[tuple[str, str, str, dict]],
    caps: dict[str, int],
    stale: bool,
    pool_full: bool = False,
) -> list[str]:
    """Short diagnosis lines for 'why aren't my jobs running?'."""
    hints: list[str] = []
    if not proxy_ok:
        hints.append("fix CADC proxy (`canfar login`) then `canfar-pool register`")
        return hints
    if not has_token:
        hints.append("wait for Condor IDTOKEN mint (~30s) then eval \"$(canfar-pool env)\"")
        return hints
    if stale:
        hints.append("scheduler status is stale; head may be stuck — ask ops if this persists")
    if not rows:
        hints.append("no idle jobs in the pool for you; check condor_q / submit path")
        return hints

    idle = sum(int(r.get("idle") or 0) for *_, r in rows)
    slots = sum(int(r.get("slots") or 0) for *_, r in rows)
    starting = sum(int(r.get("starting") or 0) for *_, r in rows)
    unclaimed = sum(int(r.get("unclaimed") or 0) for *_, r in rows)
    in_flight = sum(int(r.get("in_flight") or 0) for *_, r in rows)
    workers = slots + starting + in_flight + sum(int(r.get("retiring") or 0) for *_, r in rows)

    if idle == 0:
        hints.append("no idle jobs waiting; running work uses the slots above")
        return hints
    awaiting_condor = sum(int(r.get("unregistered") or 0) for *_, r in rows)
    if awaiting_condor:
        hints.append(f"{awaiting_condor} running Skaha worker(s) await Condor registration")
    elif starting or in_flight:
        hints.append("Skaha workers are starting; jobs should match once slots appear")
    if unclaimed > 0 and idle > 0:
        hints.append(
            f"{unclaimed} ready slot(s) unclaimed — flavour/image may not match idle jobs"
        )
    if workers == 0 and not pool_full:
        hints.append("no workers yet for your idle jobs; scheduler should launch next poll")
    # Cap pressure per image
    by_image: dict[str, int] = {}
    for _key, image, _flavour, row in rows:
        by_image[image] = by_image.get(image, 0) + int(row.get("slots") or 0) + int(
            row.get("starting") or 0
        ) + int(row.get("in_flight") or 0) + int(row.get("retiring") or 0)
    for image, used in by_image.items():
        cap = caps.get(image)
        if cap is not None and used >= cap and idle > 0:
            short = image.rsplit("/", 1)[-1]
            hints.append(f"at cap for {short} ({used}/{cap}); raise cap or wait for drain")
    return hints


def _print_submitter_scheduler_status(
    layout: PoolLayout,
    settings: Settings | None,
    login: str,
    *,
    has_token: bool,
    proxy_ok: bool,
    now: float,
) -> None:
    """Owner-scoped view from cached scheduler_status.json (no Skaha poll)."""
    if not layout.status_file.exists():
        print("scheduler no status file yet")
        return
    try:
        status = json.loads(layout.status_file.read_text())
    except (OSError, json.JSONDecodeError):
        print("scheduler status file unreadable")
        return

    rows = _owner_demand_rows(status.get("demands") or {}, login)
    idle = sum(int(r.get("idle") or 0) for *_, r in rows)
    slots = sum(int(r.get("slots") or 0) for *_, r in rows)
    starting = sum(int(r.get("starting") or 0) for *_, r in rows)
    unclaimed = sum(int(r.get("unclaimed") or 0) for *_, r in rows)
    in_flight = sum(int(r.get("in_flight") or 0) for *_, r in rows)

    retiring = sum(int(r.get("retiring") or 0) for *_, r in rows)
    print(f"jobs      {idle} idle in the pool for you")
    print(
        f"workers   {slots} matched slot(s), {starting} starting, "
        f"{unclaimed} unclaimed, {in_flight} launch in-flight, {retiring} retiring"
    )
    pool_limit = status.get("pool_limit") or 0
    pool_full = bool(pool_limit and (status.get("sessions") or 0) >= pool_limit)
    if idle and pool_full:
        print(f"capacity  pool limit of {pool_limit} workers reached")

    caps = layout.load_user_caps(login)
    if caps or rows:
        # Per-image occupancy vs cap
        by_image: dict[str, int] = {}
        for _key, image, _flavour, row in rows:
            by_image[image] = by_image.get(image, 0) + int(row.get("slots") or 0) + int(
                row.get("starting") or 0
            ) + int(row.get("in_flight") or 0) + int(row.get("retiring") or 0)
        images = sorted(set(by_image) | set(caps))
        if images:
            bits = []
            for image in images:
                short = image.rsplit("/", 1)[-1]
                used = by_image.get(image, 0)
                cap = caps.get(image)
                bits.append(f"{short} {used}/{cap if cap is not None else '?'}")
            print(f"caps      {', '.join(bits)}")

    age = now - float(status.get("time", 0)) if status.get("time") else None
    stale = bool(
        age is not None and settings is not None and age > 5 * settings.poll_interval
    )
    if age is not None:
        print(f"scheduler last poll {_age(age)} ago{'  (STALE)' if stale else ''}")

    for message in status.get("problems", []) or []:
        prefix, sep, _rest = message.partition(": ")
        if sep and prefix != login and " " not in prefix:
            continue
        print(f"          PROBLEM: {message}")

    if rows:
        print("demand")
        for _key, image, flavour, row in rows:
            short = image.rsplit("/", 1)[-1]
            print(
                f"            {flavour:<8} {short}: idle={row.get('idle')} "
                f"slots={row.get('slots')} starting={row.get('starting')} "
                f"unregistered={row.get('unregistered', 0)} "
                f"unclaimed={row.get('unclaimed')} in_flight={row.get('in_flight')}"
            )

    for hint in _submitter_hints(
        has_token=has_token, proxy_ok=proxy_ok, rows=rows, caps=caps, stale=stale, pool_full=pool_full
    ):
        print(f"hint      {hint}")


def _cmd_status(args: argparse.Namespace) -> int:
    layout = _layout(args)
    settings = layout.load_settings() if _settings_path_exists(layout) else None
    addr = layout.read_head_addr()
    pid = ops.master_pid(layout)
    now = time.time()
    print(f"pool      {layout.root}")
    print(f"domain    {settings.domain if settings else '-'}")
    print(f"head      {addr[0]}:{addr[1]}" if addr else "head      -")
    print(f"master    pid {pid}" if pid else "master    not running here")

    # Client-side proxy check: always $HOME/.ssl/cadcproxy.pem — never the
    # ops-only copy under var/registrations/ (submitters may not read that tree).
    proxy = default_certificate()
    expiry = certificate_expiry(proxy)
    proxy_ok = False
    if expiry is None:
        print(f"proxy     {proxy}  (missing or unreadable; run `canfar login`)")
    else:
        left = expiry.timestamp() - now
        if left <= 0:
            print(f"proxy     {proxy}  EXPIRED {_age(-left)} ago; run `canfar login`")
        else:
            proxy_ok = True
            print(f"proxy     {proxy}  valid for {_age(left)}")

    login = getpass.getuser()
    store = layout.token_store(settings) if settings else layout.token_store()
    ops_view = _is_ops(settings)
    if ops_view:
        # Scheduler/ops: may open every registrations/<user>/cadcproxy.pem.
        try:
            users = store.list_users()
            pending = store.users_needing_condor_token()
        except OSError as exc:
            print(f"regs      (cannot list registrations: {exc})")
        else:
            print(f"regs      {len(users)} user(s)" + (f": {', '.join(users)}" if users else ""))
            if pending:
                print(f"pending   Condor mint: {', '.join(pending)}")
    else:
        # Submitter: only own registration + IDTOKEN; never stat other users' PEMs.
        token = store.find_condor_token(login)
        own_dir = store.user_dir(login)
        has_token = token is not None
        if has_token:
            print(f"register  {login}  idtoken ready ({token.name})")
        elif own_dir.is_dir():
            print(f"register  {login}  registered; waiting for Condor IDTOKEN mint")
        else:
            print(f"register  {login}  not registered; run `canfar-pool register`")
        _print_submitter_scheduler_status(
            layout,
            settings,
            login,
            has_token=has_token,
            proxy_ok=proxy_ok,
            now=now,
        )
        return 0

    if layout.status_file.exists():
        try:
            status = json.loads(layout.status_file.read_text())
        except (OSError, json.JSONDecodeError):
            status = {}
        occupied = status.get("sessions", "-")
        pool_limit = status.get("pool_limit") or 0
        print(f"sessions  {occupied}/{pool_limit} pool-wide" if pool_limit else f"sessions  {occupied} pool-wide")
        drained = int(status.get("drained") or 0)
        if drained:
            print(
                f"retire    {drained} requested this poll"
                f" (total {status.get('drained_total', '-')})"
            )
            for reason in (status.get("drain_reasons") or [])[:10]:
                print(f"            {reason}")
        for message in status.get("problems", []) or []:
            print(f"          PROBLEM: {message}")
        age = now - float(status.get("time", 0)) if status.get("time") else None
        if age is not None and settings is not None:
            stale = age > 5 * settings.poll_interval
            print(f"scheduler last poll {_age(age)} ago{'  (STALE)' if stale else ''}")
            for key, row in sorted(status.get("demands", {}).items()):
                print(
                    f"            {key}: idle={row.get('idle')} unclaimed={row.get('unclaimed')} "
                    f"slots={row.get('slots')} starting={row.get('starting')} "
                    f"unregistered={row.get('unregistered', 0)} retiring={row.get('retiring', 0)}"
                )
    elif pid is not None:
        try:
            daemons = next(
                line for line in layout.head_config.read_text().splitlines() if line.startswith("DAEMON_LIST")
            )
        except (OSError, StopIteration):
            daemons = ""
        if "CANFAR_POOL_SCHEDULER" in daemons:
            print(f"scheduler has not polled yet; if this persists see {layout.head_log}/MasterLog")
    return 0


def _cmd_register(args: argparse.Namespace) -> int:
    layout = _layout(args)
    settings = layout.load_settings() if _settings_path_exists(layout) else Settings()

    login = getpass.getuser()
    if args.user and args.user != login:
        print(
            f"canfar-pool: Condor identity is always the login name ({login!r}); "
            f"cannot register as {args.user!r}",
            file=sys.stderr,
        )
        return 1

    source = Path(args.certificate).expanduser() if args.certificate else default_certificate()
    try:
        cert_path = ops.register_user(layout, settings, certificate=source)
    except TokenStoreError as exc:
        print(f"canfar-pool: {exc}", file=sys.stderr)
        return 1

    store = layout.token_store(settings)
    condor_path = store.condor_token_path(login)
    print(f"registered CADC certificate for {login}")
    print(f"  source:          {source}")
    print(f"  ops copy:        {cert_path}  (scheduler only; you keep using {source})")
    print(f"  Condor IDTOKEN:  {condor_path} (minted by scheduler; wait ~30s)")
    print(f'Then run:  eval "$(canfar-pool env --pool-dir {layout.root})"')
    print("  (the eval is required — do not run canfar-pool env as a bare command)")
    return 0


def _install_client_condor_token(layout: PoolLayout, settings: Settings) -> Path | None:
    """Copy the ops-minted Condor IDTOKEN into ~/.condor/tokens.d for this login."""
    user = getpass.getuser()
    store = layout.token_store(settings)
    src = store.find_condor_token(user)
    if src is None:
        return None
    client_dir = Path.home() / ".condor" / "tokens.d"
    client_dir.mkdir(parents=True, exist_ok=True)
    dest = client_dir / f"{user}@{settings.domain}"
    dest.write_text(src.read_text())
    dest.chmod(0o600)
    return dest


def _cmd_env(args: argparse.Namespace) -> int:
    from .condor_config import render_env

    layout = _layout(args)
    settings = layout.load_settings()
    if layout.env_file.exists():
        print(layout.env_file.read_text(), end="")
    else:
        print(render_env(layout, settings), end="")
    installed = _install_client_condor_token(layout, settings)
    # Literal path — avoid nested ${...:-...} so a mistaken bare "$(canfar-pool env)"
    # is less confusing; eval still works the same.
    token_dir = Path.home() / ".condor" / "tokens.d"
    print(f"export _CONDOR_SEC_TOKEN_DIRECTORY={token_dir}")
    if installed is None:
        print(
            "# warning: no Condor IDTOKEN yet; wait for scheduler mint after register, then:",
            file=sys.stderr,
        )
        print(
            f'#   eval "$(canfar-pool env --pool-dir {layout.root})"',
            file=sys.stderr,
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--pool-dir",
        default=str(pool_dir_from_env()),
        help="pool directory (default: $CANFAR_POOL_DIR or %(default)s)",
    )
    common.add_argument("-v", "--verbose", action="store_true")
    common_after = argparse.ArgumentParser(add_help=False)
    common_after.add_argument("--pool-dir", default=argparse.SUPPRESS)
    common_after.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        prog="canfar-pool",
        description="An HTCondor pool whose execute nodes are Skaha headless sessions.",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", parents=[common_after], help="create signing key and configs")
    init.add_argument("--port", type=int, default=None)
    init.set_defaults(func=_cmd_init)

    start = sub.add_parser("start", parents=[common_after], help="start the schedd on this host")
    start.add_argument("--port", type=int, default=None)
    start.add_argument("--no-scheduler", action="store_true")
    start.set_defaults(func=_cmd_start)

    restart = sub.add_parser(
        "restart",
        parents=[common_after],
        help="restart the head in this session after the previous container died (keeps spool)",
    )
    restart.add_argument("--no-scheduler", action="store_true")
    restart.set_defaults(func=_cmd_restart)

    stop = sub.add_parser("stop", parents=[common_after], help="stop the head; queued jobs are kept")
    stop.set_defaults(func=_cmd_stop)

    status = sub.add_parser(
        "status",
        parents=[common_after],
        help="pool health; submitters see own jobs/workers/caps (cached, no Skaha poll)",
    )
    status.set_defaults(func=_cmd_status)

    reg = sub.add_parser(
        "register",
        parents=[common_after],
        help="copy ~/.ssl/cadcproxy.pem into the registration dir (Condor IDTOKEN minted by scheduler)",
    )
    reg.add_argument(
        "--user",
        default=None,
        help="must match the current login name if set (Condor identity is never chosen)",
    )
    reg.add_argument(
        "--certificate",
        default=None,
        help="proxy PEM to copy (default: $HOME/.ssl/cadcproxy.pem)",
    )
    reg.set_defaults(func=_cmd_register)

    env = sub.add_parser("env", parents=[common_after], help="print the shell lines to eval before submitting")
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
    raise SystemExit(main())
