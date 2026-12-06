"""Stop a job before it takes its worker session down with it.

A Skaha session is one pod with a memory limit, and the kernel kills
every process of a pod that reaches it (``memory.oom.group``).  HTCondor
cannot give the job a cgroup of its own, because the cgroup tree is
read-only in the pod.  So when a job outgrows its session the whole
worker vanishes: the job is neither failed nor held, the schedd waits
for the worker until the job lease runs out, and the job then starts
again with the memory it already did not fit in.

This guard runs next to ``condor_master`` in every worker.  It watches
the pod's own memory accounting, the same figures the kernel acts on,
and kills the job's processes when the memory that cannot be reclaimed
comes within a margin of the limit.  The starter then reports a job
that died of a signal, which is what a cgroup out-of-memory kill looks
like on an ordinary HTCondor pool, and what ``ctrl_bps_htcondor`` turns
into a hold and a retry with more memory.

The module uses the standard library only and is run as a script, with
whatever ``python3`` the image has.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

__all__ = ["job_pids", "main", "read_limit", "read_usage", "threshold"]

CGROUP = Path("/sys/fs/cgroup")
MB = 1 << 20


def read_limit(cgroup: Path = CGROUP) -> int | None:
    """Return the pod's memory limit in bytes, or `None` if it has none."""
    try:
        text = (cgroup / "memory.max").read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def read_current(cgroup: Path = CGROUP) -> int:
    """Return all memory charged to the pod, page cache included."""
    return int((cgroup / "memory.current").read_text())


def read_usage(cgroup: Path = CGROUP) -> int:
    """Return the pod's memory that the kernel cannot reclaim, in bytes.

    Page cache and reclaimable slab are given back under pressure, so they
    do not bring the pod closer to its limit; shared memory is counted as
    page cache by the kernel but cannot be dropped without swap.
    """
    stat: dict[str, int] = {}
    for line in (cgroup / "memory.stat").read_text().splitlines():
        key, _, value = line.partition(" ")
        if key in ("file", "shmem", "slab_reclaimable"):
            stat[key] = int(value)
    reclaimable = stat.get("file", 0) - stat.get("shmem", 0) + stat.get("slab_reclaimable", 0)
    return max(0, read_current(cgroup) - max(0, reclaimable))


def threshold(limit: int, margin: float, min_margin: int) -> int:
    """Return the usage in bytes above which the job is killed.

    The guard polls, so the margin has to hold what a job can allocate
    between two polls.  The floor is about one more full-frame exposure
    (image, mask and variance of a 4k x 4k detector), which arrives in a
    single allocation.

    Parameters
    ----------
    limit : `int`
        Memory limit of the pod, bytes.
    margin : `float`
        Fraction of the limit kept free.
    min_margin : `int`
        Least number of bytes kept free, whatever the fraction gives.
    """
    return limit - max(int(limit * margin), min_margin)


def job_pids(proc: Path = Path("/proc")) -> list[int]:
    """Return the pids of all processes started by a ``condor_starter``."""
    parent: dict[int, int] = {}
    starters: list[int] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue  # the process ended while we were looking
        # "pid (comm) state ppid ...": comm may itself hold spaces or ")".
        head, _, tail = stat.rpartition(")")
        pid = int(entry.name)
        parent[pid] = int(tail.split()[1])
        if head.partition("(")[2] == "condor_starter":
            starters.append(pid)

    children: dict[int, list[int]] = {}
    for pid, ppid in parent.items():
        children.setdefault(ppid, []).append(pid)
    found: list[int] = []
    todo = list(starters)
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return sorted(found)


def _say(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} memguard: {message}", flush=True)


def watch(limit: int, kill_above: int, interval: float, cgroup: Path = CGROUP) -> None:
    """Poll the pod's memory for ever; kill the job when it is too high."""
    warned = False
    while True:
        time.sleep(interval)
        # One small file per poll; the detailed figures only when close.
        if read_current(cgroup) <= kill_above:
            continue
        used = read_usage(cgroup)
        if used <= kill_above:
            continue
        pids = job_pids()
        if not pids:
            if not warned:
                _say(f"{used // MB} MB of {limit // MB} MB in use, but no job is running")
                warned = True
            time.sleep(2)
            continue
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass  # already gone
        _say(
            f"{used // MB} MB of {limit // MB} MB in use (over {kill_above // MB} MB): "
            f"killed the job, pid(s) {' '.join(map(str, pids))}"
        )
        time.sleep(2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--margin", type=float, default=0.05, help="fraction of the limit kept free")
    parser.add_argument("--min-margin-mb", type=int, default=256, help="least memory kept free, MB")
    parser.add_argument("--interval", type=float, default=0.2, help="seconds between polls")
    args = parser.parse_args(argv)

    limit = read_limit()
    if limit is None:
        _say("this session has no readable memory limit; not guarding")
        return 0
    kill_above = threshold(limit, args.margin, args.min_margin_mb * MB)
    _say(f"limit {limit // MB} MB; a job is killed above {kill_above // MB} MB")
    try:
        watch(limit, kill_above, args.interval)
    except OSError as exc:
        _say(f"cannot read the memory accounting: {exc}; not guarding")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
