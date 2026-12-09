"""Network probe: can Skaha session pods reach each other over TCP?

An HTCondor pool needs the execute nodes (headless sessions) to open a TCP
connection to the central manager (the head session).  Whether the cluster
allows that is not documented, so it is measured: the head starts a
listener, launches one small headless session running the ``worker`` role
of this module, and the two sides try to connect to each other.

The worker role uses only the standard library so that it can run with the
image's system Python before any environment is set up.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

__all__ = ["local_ip", "pick_listen_port", "run_head", "run_worker", "tcp_open", "try_connect"]


def tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    """Return True if a TCP connect to ``host:port`` succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False

GREETING = b"canfar-pool-probe-ok\n"
DEFAULT_PORT = 9618
DEFAULT_IMAGE = "images.canfar.net/lsst/sciplat-lab:latest_daily"


def pick_listen_port(preferred: int) -> int:
    """Return ``preferred`` if free, otherwise another free TCP port.

    The Condor head already binds the pool port (default 9618), so the
    probe must not insist on that port when the pool is running.
    """
    for port in (preferred, preferred + 10000, preferred + 10001):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", port))
        except OSError:
            continue
        finally:
            sock.close()
        return port
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("0.0.0.0", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def local_ip() -> str:
    """Return the address this pod uses for outbound traffic.

    No packet is sent: connecting a UDP socket only selects a route.
    """
    target = os.environ.get("KUBERNETES_SERVICE_HOST", "10.255.255.255")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect((target, 443))
            return sock.getsockname()[0]
        except OSError:
            return socket.gethostbyname(socket.gethostname())


def try_connect(host: str, port: int, timeout: float = 5.0, expect_greeting: bool = False) -> dict[str, Any]:
    """Try one TCP connection and say how it ended.

    Returns
    -------
    result : `dict`
        ``outcome`` is ``open``, ``refused``, ``timeout`` or ``error``.
        ``refused`` still means the packet reached the other pod: nothing
        was listening, but the network did not drop it.
    """
    result: dict[str, Any] = {"host": host, "port": port}
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            result["outcome"] = "open"
            if expect_greeting:
                sock.settimeout(timeout)
                try:
                    result["greeting"] = sock.recv(64) == GREETING
                except OSError as exc:
                    result["greeting"] = False
                    result["detail"] = repr(exc)
    except ConnectionRefusedError:
        result["outcome"] = "refused"
    except (TimeoutError, socket.timeout):
        result["outcome"] = "timeout"
    except OSError as exc:
        result["outcome"] = "error"
        result["detail"] = repr(exc)
    result["seconds"] = round(time.monotonic() - start, 3)
    return result


class _Listener:
    """Accept connections on a port and greet each one."""

    def __init__(self, port: int) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))
        self.sock.listen(8)
        self.sock.settimeout(1.0)
        self.peers: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = self.sock.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            with conn:
                self.peers.append(addr[0])
                try:
                    conn.sendall(GREETING)
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self.sock.close()


def _write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def _wait_for(path: Path, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(2)
    return path.exists()


def run_worker(probe_dir: Path, listen_seconds: float = 180.0) -> int:
    """Run inside the headless session: connect to the head, then listen."""
    head = json.loads((probe_dir / "head.json").read_text())
    port = int(head["port"])
    listener = _Listener(port)
    me = {"ip": local_ip(), "hostname": socket.gethostname(), "port": port}
    _write_json(probe_dir / "worker.json", me)

    results = {
        "worker": me,
        "to_head": [
            try_connect(host, int(p), expect_greeting=greet)
            for host, p, greet in head["targets"]
        ],
    }
    _write_json(probe_dir / "worker_result.json", results)

    # Stay up so the head can try the reverse direction.
    _wait_for(probe_dir / "reverse_done", listen_seconds)
    results["listener_peers"] = listener.peers
    listener.close()
    _write_json(probe_dir / "worker_result.json", results)
    return 0


def run_head(
    probe_dir: Path,
    image: str = DEFAULT_IMAGE,
    port: int = DEFAULT_PORT,
    wait_seconds: float = 900.0,
    extra_targets: list[tuple[str, int]] | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """Launch the probe session from the head and collect both directions."""
    from .skaha import SkahaClient

    probe_dir.mkdir(parents=True, exist_ok=True)
    for name in ("head.json", "worker.json", "worker_result.json", "reverse_done", "result.json"):
        (probe_dir / name).unlink(missing_ok=True)

    preferred = port
    port = pick_listen_port(preferred)
    try:
        listener = _Listener(port)
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.EADDRINUSE:
            raise OSError(
                errno.EADDRINUSE,
                f"probe port {port} is already in use "
                f"(often the Condor head on the pool port {preferred}); "
                f"re-run with: canfar-pool probe --port {preferred + 10000}",
            ) from exc
        raise
    ip = local_ip()
    targets: list[tuple[str, int, bool]] = [(ip, port, True)]
    targets += [(host, p, False) for host, p in (extra_targets or [])]
    _write_json(probe_dir / "head.json", {"ip": ip, "port": port, "targets": targets})

    script = Path(__file__).resolve()
    if client is None:
        raise TypeError("run_head requires a SkahaClient with certificate and url")
    name = f"cfp-probe-{int(time.time()) % 100000}"
    ids = client.create(
        name=name,
        image=image,
        cores=1,
        ram=1,
        cmd="python3",
        args=f"{script} worker --dir {probe_dir}",
        env={},
    )
    summary: dict[str, Any] = {"head_ip": ip, "port": port, "session_ids": ids, "session_name": name}
    try:
        if not _wait_for(probe_dir / "worker.json", wait_seconds):
            summary["error"] = f"probe session did not start within {wait_seconds:.0f}s"
            return summary
        worker = json.loads((probe_dir / "worker.json").read_text())
        summary["worker_ip"] = worker["ip"]
        summary["head_to_worker"] = try_connect(worker["ip"], int(worker["port"]), expect_greeting=True)
        _wait_for(probe_dir / "worker_result.json", 60)
        (probe_dir / "reverse_done").write_text("done\n")
        time.sleep(6)
        result = json.loads((probe_dir / "worker_result.json").read_text())
        summary["worker_to_head"] = result["to_head"]
        summary["head_listener_peers"] = listener.peers
        summary["worker_listener_peers"] = result.get("listener_peers", [])
        first = result["to_head"][0]
        summary["worker_to_head_open"] = first["outcome"] == "open" and bool(first.get("greeting"))
        reverse = summary["head_to_worker"]
        summary["head_to_worker_open"] = reverse["outcome"] == "open" and bool(reverse.get("greeting"))
        return summary
    finally:
        listener.close()
        _write_json(probe_dir / "result.json", summary)
        if ids:
            try:
                client.destroy(ids)
            except Exception as exc:  # noqa: BLE001 - the session exits on its own
                summary["destroy_error"] = repr(exc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="role", required=True)
    worker = sub.add_parser("worker", help="run inside the headless probe session")
    worker.add_argument("--dir", type=Path, required=True)
    worker.add_argument("--listen-seconds", type=float, default=180.0)
    args = parser.parse_args(argv)
    if args.role == "worker":
        return run_worker(args.dir, args.listen_seconds)
    return 2


if __name__ == "__main__":
    sys.exit(main())
