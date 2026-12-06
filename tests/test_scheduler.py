"""The scheduler's launch arithmetic, against fake HTCondor and Skaha."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from conftest import C1M4, C10M32, IMAGE, IMAGE2

from canfar_pool.image import slug
from canfar_pool.scheduler import _LISTING_GRACE


def test_one_worker_per_idle_job(rig):
    rig.poller.set_idle(c1_m4=3)
    status = rig.step()
    key = rig.demand_key()
    assert status["demands"][key]["launched"] == 3
    assert rig.executor.run_all() == 1
    (call,) = rig.skaha.creates
    assert (call["cores"], call["ram"], call["replicas"], call["image"]) == (1, 4, 3, IMAGE)
    assert call["name"].startswith(rig.layout.session_prefix)
    assert slug(IMAGE) in call["name"]
    assert call["env"]["CANFAR_POOL_BASE"] == call["name"]
    assert call["env"]["CANFAR_POOL_IMAGE"] == IMAGE


def test_single_worker_name_carries_replica_suffix(rig):
    rig.poller.set_idle(c1_m4=1)
    rig.step()
    rig.executor.run_all()
    (call,) = rig.skaha.creates
    assert call["name"] == call["env"]["CANFAR_POOL_BASE"] + "-1"


def test_no_second_launch_while_create_is_in_flight(rig):
    rig.poller.set_idle(c1_m4=5)
    rig.step()
    assert len(rig.executor.pending) == 1
    key = rig.demand_key()
    for _ in range(3):
        status = rig.step()
        assert status["demands"][key]["in_flight"] == 5
        assert status["demands"][key]["launched"] == 0
    assert len(rig.executor.pending) == 1
    rig.executor.run_all()
    assert rig.skaha.requested == 5


def test_accepted_sessions_count_before_the_listing_shows_them(rig):
    rig.poller.set_idle(c1_m4=5)
    rig.step()
    rig.executor.run_all()
    key = rig.demand_key()
    status = rig.step()
    assert status["demands"][key]["starting"] == 5
    assert status["demands"][key]["launched"] == 0
    assert status["sessions"] == 5
    rig.skaha.publish()
    status = rig.step()
    assert status["demands"][key]["starting"] == 5
    assert rig.skaha.requested == 5


def test_accepted_session_that_never_appears_is_replaced(rig):
    rig.poller.set_idle(c1_m4=2)
    rig.step()
    rig.executor.run_all()
    rig.skaha.unpublished.clear()
    rig.clock.advance(_LISTING_GRACE + 1)
    status = rig.step()
    assert status["demands"][rig.demand_key()]["launched"] == 2


def test_starting_sessions_are_not_launched_again(rig):
    rig.poller.set_idle(c1_m4=3)
    rig.skaha.add(rig.session_name(tag="abc"), "Pending")
    # second session with different stamp
    name2 = f"{rig.layout.session_prefix}{slug(IMAGE)}-c1-m4-def-2"
    rig.skaha.add(name2, "Running")
    status = rig.step()
    row = status["demands"][rig.demand_key()]
    assert row["starting"] == 2
    assert row["launched"] == 1


def test_unclaimed_slots_take_idle_jobs_claimed_ones_do_not(rig):
    rig.poller.set_idle(c1_m4=4)
    free = rig.skaha.add(rig.session_name(tag="abc"))
    busy = rig.skaha.add(f"{rig.layout.session_prefix}{slug(IMAGE)}-c1-m4-def-1")
    rig.poller.add_slot(free, "Unclaimed")
    rig.poller.add_slot(busy, "Claimed")
    status = rig.step()
    row = status["demands"][rig.demand_key()]
    assert (row["slots"], row["unclaimed"], row["starting"]) == (2, 1, 0)
    assert row["launched"] == 3


def test_slot_of_a_session_that_is_gone_does_not_stand_in_for_a_worker(rig):
    rig.poller.set_idle(c1_m4=1)
    rig.poller.add_slot({"id": "gone", "name": rig.session_name(tag="abc")}, "Unclaimed")
    status = rig.step()
    row = status["demands"][rig.demand_key()]
    assert (row["slots"], row["unclaimed"]) == (0, 0)
    assert row["launched"] == 1


def test_registration_is_matched_by_name_when_the_id_is_unknown(rig):
    rig.poller.set_idle(c1_m4=1)
    session = rig.skaha.add(rig.session_name(tag="abc"))
    rig.poller.add_slot(dict(session, id=""), "Claimed")
    status = rig.step()
    assert status["demands"][rig.demand_key()]["starting"] == 0


def test_each_flavour_gets_its_own_sessions(rig):
    rig.poller.set_idle(c1_m4=2, c10_m32=1)
    rig.step()
    rig.executor.run_all()
    sizes = sorted((c["cores"], c["ram"], c["replicas"]) for c in rig.skaha.creates)
    assert sizes == [(1, 4, 2), (10, 32, 1)]


def test_a_worker_of_another_flavour_does_not_count(rig):
    rig.poller.set_idle(c10_m32=1)
    small = rig.skaha.add(rig.session_name(C1M4, tag="abc"))
    rig.poller.add_slot(small, "Unclaimed")
    status = rig.step()
    assert status["demands"][rig.demand_key(C10M32)]["launched"] == 1


def test_requests_are_split_into_batches(make_rig):
    rig = make_rig(create_batch=4, max_new_per_cycle=10, max_workers=200)
    rig.poller.set_idle(c1_m4=50)
    status = rig.step()
    assert status["demands"][rig.demand_key()]["launched"] == 10
    rig.executor.run_all()
    assert sorted(c["replicas"] for c in rig.skaha.creates) == [2, 4, 4]


def test_per_image_cap_limits_launches(make_rig):
    rig = make_rig(images={IMAGE: 5})
    rig.poller.set_idle(c1_m4=4, c10_m32=4)
    rig.skaha.add(rig.session_name(tag="abc"), "Pending")
    status = rig.step()
    launched = sum(row["launched"] for row in status["demands"].values())
    assert launched == 4
    assert status["images"][IMAGE]["sessions"] == 5
    assert rig.step()["demands"][rig.demand_key(C10M32)]["launched"] == 0


def test_idle_job_for_disabled_image_is_reported_not_launched(make_rig):
    rig = make_rig(images={IMAGE: 10})
    rig.poller.set_idle(IMAGE2, c1_m4=2)
    status = rig.step()
    assert rig.executor.pending == []
    assert any(IMAGE2 in p and "not enabled" in p for p in status["problems"])


def test_settings_reload_picks_up_new_image_cap(make_rig):
    rig = make_rig(images={IMAGE: 1})
    rig.poller.set_idle(c1_m4=5)
    assert rig.step()["demands"][rig.demand_key()]["launched"] == 1
    rig.executor.run_all()
    # Raise the cap on disk; next poll must see it without restarting.
    settings = rig.layout.load_settings()
    settings.images[IMAGE] = 10
    # Ensure mtime changes even on fast filesystems.
    import os
    import time

    time.sleep(0.01)
    rig.layout.save_settings(settings)
    os.utime(rig.layout.settings_file, None)
    status = rig.step()
    # 1 accepted (from previous create) + room for 9 more, but only 4 idle left after...
    # Actually idle is still 5; 1 accepted counts as starting; need 4 more; cap room = 10-1 = 9.
    assert status["demands"][rig.demand_key()]["launched"] == 4


def test_failed_create_leaves_the_demand_alone_for_a_while(rig):
    rig.poller.set_idle(c1_m4=2, c10_m32=1)
    rig.skaha.create_error = RuntimeError("503 from skaha")
    rig.step()
    rig.executor.run_all()
    rig.skaha.create_error = None
    assert len(rig.skaha.creates) == 2

    status = rig.step()
    assert all(row["launched"] == 0 for row in status["demands"].values())
    assert any("503 from skaha" in p for p in status["problems"])

    rig.clock.advance(rig.settings.create_cooldown + 1)
    status = rig.step()
    assert status["demands"][rig.demand_key()]["launched"] == 2
    assert status["problems"] == []


def test_running_session_without_a_slot_is_deleted_after_the_timeout(rig):
    stuck = rig.skaha.add(rig.session_name(tag="abc"), "Running")
    queued = rig.skaha.add(f"{rig.layout.session_prefix}{slug(IMAGE)}-c1-m4-def-1", "Pending")
    joined = rig.skaha.add(f"{rig.layout.session_prefix}{slug(IMAGE)}-c1-m4-ghi-1", "Running")
    rig.poller.add_slot(joined, "Claimed")
    rig.step()
    rig.clock.advance(rig.settings.register_timeout - 5)
    rig.step()
    assert rig.skaha.destroyed == []
    rig.clock.advance(10)
    rig.step()
    assert rig.skaha.destroyed == [stuck["id"]]
    assert queued["id"] not in rig.skaha.destroyed
    assert rig.scheduler.reaped_total == 1


def test_a_session_that_joins_in_time_is_kept(rig):
    session = rig.skaha.add(rig.session_name(tag="abc"), "Running")
    rig.step()
    rig.clock.advance(rig.settings.register_timeout - 5)
    rig.poller.add_slot(session)
    rig.step()
    rig.clock.advance(rig.settings.register_timeout)
    rig.step()
    assert rig.skaha.destroyed == []


def test_sessions_of_other_tools_are_neither_counted_nor_deleted(make_rig):
    rig = make_rig(images={IMAGE: 2})
    for n in range(5):
        rig.skaha.add(f"bps-canfar-20261202t035821z-c1-m4-{n}", "Running")
    rig.poller.set_idle(c1_m4=2)
    status = rig.step()
    assert status["sessions"] == 0
    assert status["demands"][rig.demand_key()]["launched"] == 2
    rig.clock.advance(rig.settings.register_timeout * 3)
    rig.step()
    assert rig.skaha.destroyed == []


def test_finished_sessions_are_not_counted(rig):
    rig.skaha.add(rig.session_name(tag="abc"), "Succeeded")
    rig.skaha.add(f"{rig.layout.session_prefix}{slug(IMAGE)}-c1-m4-def-1", "Terminating")
    rig.poller.set_idle(c1_m4=1)
    status = rig.step()
    assert status["sessions"] == 0
    assert status["demands"][rig.demand_key()]["launched"] == 1


def test_nothing_is_launched_when_the_listing_fails(rig):
    rig.poller.set_idle(c1_m4=3)
    rig.skaha.list_error = RuntimeError("certificate expired")
    status = rig.step()
    assert rig.executor.pending == []
    assert any("cannot list Skaha sessions" in p for p in status["problems"])


def test_nothing_is_launched_when_the_pool_cannot_be_read(rig):
    rig.poller.error = RuntimeError("collector down")
    status = rig.step()
    assert rig.executor.pending == []
    assert any("collector down" in p for p in status["problems"])


def test_job_larger_than_any_session_is_reported_not_launched(rig):
    rig.poller.set_idle(c32_m64=2)
    status = rig.step()
    assert rig.executor.pending == []
    assert any("c32-m64" in p and "cannot run" in p for p in status["problems"])


def test_certificate_expiry_is_reported(rig):
    now = datetime.fromtimestamp(rig.clock.now, UTC)
    rig.cert_expiry = now + timedelta(hours=3)
    assert any("expires in 3.0 h" in p for p in rig.step()["problems"])
    rig.cert_expiry = now - timedelta(hours=1)
    assert any("has expired" in p for p in rig.step()["problems"])
    rig.cert_expiry = None
    assert any("no CADC certificate" in p for p in rig.step()["problems"])
    rig.cert_expiry = now + timedelta(days=3)
    assert rig.step()["problems"] == []


def test_status_file_is_what_step_returned(rig):
    rig.poller.set_idle(c1_m4=1)
    status = rig.step()
    assert json.loads(rig.layout.status_file.read_text()) == status
    assert status["time"] == rig.clock.now


def test_queue_drained_launches_nothing(rig):
    session = rig.skaha.add(rig.session_name(tag="abc"))
    rig.poller.add_slot(session, "Unclaimed")
    status = rig.step()
    assert rig.executor.pending == []
    assert status["demands"][rig.demand_key()]["launched"] == 0


def test_flavour_constants_are_what_the_tests_assume():
    assert (C1M4.name, C10M32.name) == ("c1-m4", "c10-m32")
