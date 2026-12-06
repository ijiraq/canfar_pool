"""The worker's memory guard, against a made-up cgroup and /proc."""

from __future__ import annotations

from pathlib import Path

from canfar_pool import memguard

GB = 1 << 30
MB = 1 << 20


def make_cgroup(tmp_path: Path, limit: str, current: int, **stat: int) -> Path:
    (tmp_path / "memory.max").write_text(f"{limit}\n")
    (tmp_path / "memory.current").write_text(f"{current}\n")
    lines = "".join(f"{key} {value}\n" for key, value in stat.items())
    (tmp_path / "memory.stat").write_text(lines)
    return tmp_path


def make_proc(tmp_path: Path, table: dict[int, tuple[str, int]]) -> Path:
    for pid, (comm, ppid) in table.items():
        entry = tmp_path / str(pid)
        entry.mkdir()
        (entry / "stat").write_text(f"{pid} ({comm}) S {ppid} {pid} {pid} 0 -1 4194560\n")
    (tmp_path / "meminfo").write_text("not a process\n")
    return tmp_path


def test_limit_is_read_in_bytes(tmp_path):
    assert memguard.read_limit(make_cgroup(tmp_path, str(4 * GB), 0)) == 4 * GB


def test_a_pod_without_a_limit_has_none(tmp_path):
    assert memguard.read_limit(make_cgroup(tmp_path, "max", 0)) is None
    assert memguard.read_limit(tmp_path / "missing") is None


def test_page_cache_does_not_count_as_used(tmp_path):
    cgroup = make_cgroup(
        tmp_path, str(4 * GB), 3 * GB, anon=1 * GB, file=1500 * MB, shmem=0, slab_reclaimable=500 * MB
    )
    assert memguard.read_usage(cgroup) == 3 * GB - 2000 * MB


def test_shared_memory_counts_although_the_kernel_files_it_as_cache(tmp_path):
    cgroup = make_cgroup(tmp_path, str(4 * GB), 3 * GB, file=2 * GB, shmem=2 * GB)
    assert memguard.read_usage(cgroup) == 3 * GB


def test_margin_is_a_fraction_with_a_floor():
    assert memguard.threshold(192 * GB, 0.05, 256 * MB) == 192 * GB - int(192 * GB * 0.05)
    assert memguard.threshold(4 * GB, 0.05, 256 * MB) == 4 * GB - 256 * MB


def test_only_what_a_starter_started_is_a_job(tmp_path):
    proc = make_proc(
        tmp_path,
        {
            1: ("bash", 0),
            10: ("condor_master", 1),
            11: ("condor_procd", 10),
            12: ("condor_startd", 10),
            20: ("condor_starter", 12),
            30: ("bash", 20),
            31: ("python (pipetask) x", 30),
            32: ("python", 31),
            40: ("python3", 1),
        },
    )
    assert memguard.job_pids(proc) == [30, 31, 32]


def test_no_starter_no_job(tmp_path):
    proc = make_proc(tmp_path, {1: ("bash", 0), 10: ("condor_master", 1), 12: ("condor_startd", 10)})
    assert memguard.job_pids(proc) == []
