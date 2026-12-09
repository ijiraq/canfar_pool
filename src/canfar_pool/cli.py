"""``canfar-pool``: init, start, stop, register, and inspect the pool."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
import time
from pathlib import Path

from . import head, ops
from .auth import DEFAULT_CERTIFICATE
from .layout import PoolLayout, Settings, pool_dir_from_env
from .token_store import TokenStoreError

__all__ = ["main"]


def _layout(args: argparse.Namespace) -> PoolLayout:
    return PoolLayout(Path(args.pool_dir).resolve())


def _settings_path_exists(layout: PoolLayout) -> bool:
    return layout.settings_file.exists() or layout.legacy_settings_file.exists()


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


def _cmd_status(args: argparse.Namespace) -> int:
    layout = _layout(args)
    settings = layout.load_settings() if _settings_path_exists(layout) else None
    addr = layout.read_head_addr()
    pid = ops.master_pid(layout)
    print(f"pool      {layout.root}")
    print(f"domain    {settings.domain if settings else '-'}")
    print(f"head      {addr[0]}:{addr[1]}" if addr else "head      -")
    print(f"master    pid {pid}" if pid else "master    not running here")
    store = layout.token_store(settings) if settings else layout.token_store()
    users = store.list_users()
    pending = store.users_needing_condor_token()
    print(f"regs      {len(users)} user(s)" + (f": {', '.join(users)}" if users else ""))
    if pending:
        print(f"pending   Condor mint: {', '.join(pending)}")
    if layout.status_file.exists():
        try:
            status = json.loads(layout.status_file.read_text())
        except (OSError, json.JSONDecodeError):
            status = {}
        print(f"sessions  {status.get('sessions', '-')}")
        for message in status.get("problems", []) or []:
            print(f"          PROBLEM: {message}")
        now = time.time()
        age = now - float(status.get("time", 0)) if status.get("time") else None
        if age is not None and settings is not None:
            stale = age > 5 * settings.poll_interval
            print(f"scheduler last poll {_age(age)} ago{'  (STALE)' if stale else ''}")
            for key, row in sorted(status.get("demands", {}).items()):
                print(
                    f"            {key}: idle={row.get('idle')} unclaimed={row.get('unclaimed')} "
                    f"slots={row.get('slots')} starting={row.get('starting')}"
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

    source = Path(args.certificate).expanduser() if args.certificate else DEFAULT_CERTIFICATE
    try:
        cert_path = ops.register_user(layout, settings, certificate=source)
    except TokenStoreError as exc:
        print(f"canfar-pool: {exc}", file=sys.stderr)
        return 1

    store = layout.token_store(settings)
    condor_path = store.condor_token_path(login)
    print(f"registered CADC certificate for {login}")
    print(f"  source:          {source}")
    print(f"  stored:          {cert_path}")
    print(f"  Condor IDTOKEN:  {condor_path} (minted by scheduler; wait then env)")
    print(f'submit: eval "$(canfar-pool env --pool-dir {layout.root})"')
    return 0


def _install_client_condor_token(layout: PoolLayout, settings: Settings) -> Path | None:
    """Copy the ops-minted Condor IDTOKEN into ~/.condor/tokens.d for this login."""
    user = getpass.getuser()
    store = layout.token_store(settings)
    src = store.condor_token_path(user)
    if not src.is_file():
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
    print('export _CONDOR_SEC_TOKEN_DIRECTORY="${_CONDOR_SEC_TOKEN_DIRECTORY:-$HOME/.condor/tokens.d}"')
    if installed is None:
        print(
            "# warning: no Condor IDTOKEN yet; wait for scheduler mint after register",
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

    status = sub.add_parser("status", parents=[common_after], help="head, registrations, and scheduler summary")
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
