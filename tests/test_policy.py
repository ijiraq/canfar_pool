"""The ClassAd expressions of the rendered configuration, evaluated."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from canfar_pool.condor_config import render_head, render_worker
from canfar_pool.layout import PoolLayout, Settings

classad = pytest.importorskip("classad2")

MEM_HOLD = (
    "(LastHoldReasonCode =?= 34 && LastHoldReasonSubCode =?= 0"
    " || LastHoldReasonCode =?= 3 && LastHoldReasonSubCode =?= 34)"
)
BPS_REQUEST_MEMORY = (
    f"(LastJobStatus =?= 5 && {MEM_HOLD})"
    " ? min({int(4096 * pow(2, NumJobStarts)), 196608})"
    " : min({max({4096, MemoryUsage ?: 0}), 196608})"
)

IMAGE = "images.canfar.net/lsst/sciplat-lab:20261107"


def macros(text: str) -> dict[str, str]:
    found = dict(re.findall(r"^([A-Za-z_0-9]+) = (.*)$", text, flags=re.MULTILINE))

    def expand(name: str, seen: frozenset[str] = frozenset()) -> str:
        if name in seen:
            return ""
        return re.sub(r"\$\((\w+)\)", lambda m: expand(m.group(1), seen | {name}), found.get(name, ""))

    return {name: expand(name) for name in found}


def job(**attrs: object) -> classad.ClassAd:
    ad = classad.ClassAd(
        {
            "JobUniverse": 5,
            "RequestCpus": 1,
            "JobStatus": 1,
            "NumJobStarts": 0,
            "CanfarImage": IMAGE,
            "Owner": "alice",
        }
    )
    ad["RequestMemory"] = classad.ExprTree(BPS_REQUEST_MEMORY)
    for name, value in attrs.items():
        ad[name] = value
    return ad


def worker(
    tmp_path: Path,
    cpus: int,
    memory_mb: int,
    image: str = IMAGE,
    owner: str = "alice",
    flavour: str = "",
) -> classad.ClassAd:
    settings = Settings(service_user="alice", default_image=IMAGE)
    start = macros(render_worker(PoolLayout(tmp_path), settings))["START"]
    attrs: dict[str, object] = {
        "Cpus": cpus,
        "Memory": memory_mb,
        "CanfarImage": image,
        "CanfarOwner": owner,
    }
    if flavour:
        attrs["CanfarFlavour"] = flavour
    ad = classad.ClassAd(attrs)
    ad["Requirements"] = classad.ExprTree(start)
    return ad


def starts(machine: classad.ClassAd, candidate: classad.ClassAd) -> bool:
    return candidate.matches(machine)


def test_a_new_job_starts_only_on_its_own_flavour(tmp_path):
    assert starts(worker(tmp_path, 1, 4096), job())
    assert not starts(worker(tmp_path, 1, 8192), job())
    assert not starts(worker(tmp_path, 2, 4096), job())


def test_job_requires_matching_image(tmp_path):
    assert not starts(worker(tmp_path, 1, 4096, image="other:latest"), job())
    assert starts(worker(tmp_path, 1, 4096, image=IMAGE), job())


def test_job_requires_matching_owner(tmp_path):
    assert not starts(worker(tmp_path, 1, 4096, owner="bob"), job())
    assert starts(worker(tmp_path, 1, 4096, owner="alice"), job())


def test_a_job_released_after_a_memory_hold_moves_to_the_larger_flavour(tmp_path):
    released = job(LastJobStatus=5, LastHoldReasonCode=3, LastHoldReasonSubCode=34, NumJobStarts=1)
    assert released.eval("RequestMemory") == 8192
    assert starts(worker(tmp_path, 1, 8192), released)
    assert not starts(worker(tmp_path, 1, 4096), released)


def test_the_larger_worker_keeps_the_job_once_it_runs(tmp_path):
    running = job(
        JobStatus=2, LastJobStatus=1, LastHoldReasonCode=3, LastHoldReasonSubCode=34, NumJobStarts=1
    )
    assert running.eval("RequestMemory") == 4096
    assert starts(worker(tmp_path, 1, 8192), running)


def test_flexible_worker_accepts_sub_gb_and_small_jobs(tmp_path):
    flex = worker(tmp_path, 1, 32768, flavour="flex")
    tiny = job()
    tiny["RequestMemory"] = 1  # Condor default when BPS omits request_memory
    assert starts(flex, tiny)
    assert starts(flex, job(RequestMemory=2048))
    assert not starts(flex, job(RequestMemory=65536))
    assert not starts(worker(tmp_path, 1, 32768, flavour="c1-m32"), tiny)


def test_a_running_job_never_fits_a_smaller_worker(tmp_path):
    running = job(JobStatus=2, LastJobStatus=1, MemoryUsage=6000)
    assert not starts(worker(tmp_path, 1, 4096), running)


def lost_worker_hold(tmp_path: Path) -> str:
    settings = Settings(service_user="alice", default_image=IMAGE)
    text = render_head(PoolLayout(tmp_path), settings, "10.1.2.3")
    return re.search(r"SET PeriodicHold = (.*)", text).group(1)


def test_job_whose_worker_vanished_is_held_as_out_of_memory(tmp_path):
    evicted = job(
        LastJobStatus=2, VacateReasonCode=1008, LastVacateTime=2000, JobCurrentStartDate=1500, NumJobStarts=1
    )
    evicted["PeriodicHold"] = classad.ExprTree(lost_worker_hold(tmp_path))
    assert evicted.eval("PeriodicHold") is True


def test_the_hold_fires_once_per_lost_worker(tmp_path):
    hold = classad.ExprTree(lost_worker_hold(tmp_path))
    released = job(LastJobStatus=5, VacateReasonCode=1008, LastVacateTime=2000, JobCurrentStartDate=1500)
    released["PeriodicHold"] = hold
    assert released.eval("PeriodicHold") is False
    for attrs in (
        {"LastJobStatus": 2, "VacateReasonCode": 1008, "LastVacateTime": 2000, "JobCurrentStartDate": 2500},
        {"LastJobStatus": 2, "VacateReasonCode": 1005, "LastVacateTime": 3000, "JobCurrentStartDate": 2500},
        {"LastJobStatus": 2},
        {},
    ):
        ad = job(**attrs)
        ad["PeriodicHold"] = hold
        assert ad.eval("PeriodicHold") is not True, attrs


def test_head_gives_dagman_the_whole_environment(tmp_path):
    settings = Settings(service_user="alice", default_image=IMAGE)
    values = macros(render_head(PoolLayout(tmp_path), settings, "10.1.2.3"))
    assert values["DAGMAN_MANAGER_JOB_APPEND_GETENV"] == "True"
    assert values["JOB_DEFAULT_LEASE_DURATION"] == "300"
    assert 'CanfarImage = "images.canfar.net/lsst/sciplat-lab:20261107"' in render_head(
        PoolLayout(tmp_path), settings, "10.1.2.3"
    )
