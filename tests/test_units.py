"""Small units that do not need HTCondor or Skaha."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from canfar_pool import probe
from canfar_pool.condor_config import write_configs
from canfar_pool.flavour import Flavour
from canfar_pool.image import slug
from canfar_pool.launcher import Launcher
from canfar_pool.layout import PoolLayout, Settings
from canfar_pool.skaha import SkahaError, call_with_retries


def test_slug_is_stable_and_short():
    image = "images.canfar.net/lsst/sciplat-lab:20261107"
    assert slug(image) == "sciplat-lab-5fca2d"
    assert slug(image) == slug(image)
    assert slug("images.canfar.net/skaha/astroml:latest") != slug(image)
    assert len(slug(image)) <= 19


def test_flavour_from_request_fixed_and_flexible():
    assert Flavour.from_request(2, 4096) == Flavour(2, 4)
    assert Flavour.from_request(1, 1024).name == "c1-m1"
    flex = Flavour.from_request(1, None)
    assert flex.flexible and flex.name == "flex"
    assert Flavour.from_request(4, 0).flexible
    assert Flavour.from_request(1, 1).flexible  # Condor default 1 MB
    assert Flavour.from_name("flex") == Flavour(1, 0)
    assert Flavour.from_name("c2-m8") == Flavour(2, 8)
    assert Flavour.in_session_name("cfs-alice-img-flex-abc-1") == Flavour(1, 0)
    assert Flavour.in_session_name("cfs-alice-img-c2-m8-abc-1") == Flavour(2, 8)


def test_settings_round_trip(tmp_path: Path):
    layout = PoolLayout(tmp_path)
    settings = Settings(service_user="alice", default_image="img:1", default_max_workers=20)
    layout.save_settings(settings)
    loaded = layout.load_settings()
    assert loaded == settings
    data = json.loads(layout.settings_file.read_text())
    data["from_the_future"] = 1
    layout.settings_file.write_text(json.dumps(data))
    assert layout.load_settings() == settings
    write_configs(layout, settings, "10.0.0.1")
    for path in (layout.head_config, layout.worker_config, layout.env_file, layout.scheduler_env_file):
        assert path.read_text()
    assert f"CONDOR_CONFIG={layout.head_config}" in layout.env_file.read_text()
    assert "CANFAR_POOL_DIR" in layout.env_file.read_text()
    assert 'SET CanfarImage = "img:1"' in layout.head_config.read_text()
    assert "TARGET.CanfarImage == MY.CanfarImage" in layout.worker_config.read_text()
    assert "TARGET.Owner == MY.CanfarOwner" in layout.worker_config.read_text()


def test_head_addr(tmp_path: Path):
    layout = PoolLayout(tmp_path)
    assert layout.read_head_addr() is None
    layout.head_addr.write_text("10.0.0.9:9618\n")
    assert layout.read_head_addr() == ("10.0.0.9", 9618)
    layout.head_addr.write_text("garbage\n")
    assert layout.read_head_addr() is None


def test_head_local_is_under_pool_tree(tmp_path: Path):
    a = PoolLayout(tmp_path / "a")
    b = PoolLayout(tmp_path / "b")
    assert a.head_local == a.root / "run" / "head"
    assert b.head_local == b.root / "run" / "head"
    assert a.head_local != b.head_local


def test_session_prefix_is_owner_scoped(tmp_path: Path):
    layout = PoolLayout(tmp_path)
    assert layout.session_prefix("alice").startswith("cfs-")
    assert "alice"[:8] in layout.session_prefix("alice")
    assert layout.session_prefix("alice") != layout.session_prefix("bob")


class _Recorder:
    def __init__(self):
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return [f"id{n}" for n in range(kwargs["replicas"])]


def test_launcher_names_and_command(tmp_path: Path):
    layout = PoolLayout(tmp_path)
    settings = Settings(service_user="alice", default_image="img:1", release_dir=str(tmp_path))
    client = _Recorder()
    launcher = Launcher(layout, settings, client, owner="alice")
    base, ids = launcher.launch("img:1", Flavour(2, 8), 3)
    other, _ = launcher.launch("img:1", Flavour(2, 8), 1)
    assert base != other
    assert len(ids) == 3
    first, second = client.calls
    assert first["name"] == base and second["name"] == other + "-1"
    prefix = layout.session_prefix("alice")
    assert Flavour.in_session_name(first["name"] + "-2", prefix) == Flavour(2, 8)
    assert first["image"] == "img:1" and first["cmd"] == "bash"
    assert first["args"] == f"{layout.startd_script(settings)} {tmp_path}"
    assert first["env"]["CANFAR_POOL_BASE"] == base
    assert first["env"]["CANFAR_POOL_IMAGE"] == "img:1"
    assert first["env"]["CANFAR_POOL_TOKEN_FILE"] == str(layout.client_tokens / "alice@canfar-shared")
    assert first["cores"] == 2 and first["ram"] == 8
    assert all(c.isalnum() or c == "-" for c in first["name"])


def test_launcher_omits_cores_and_ram_for_flexible(tmp_path: Path):
    layout = PoolLayout(tmp_path)
    settings = Settings(
        service_user="alice", default_image="img:1", release_dir=str(tmp_path), flex_ram_gb=32
    )
    client = _Recorder()
    launcher = Launcher(layout, settings, client, owner="alice")
    base, _ = launcher.launch("img:1", Flavour(1, 0), 1)
    call = client.calls[0]
    assert call["cores"] is None and call["ram"] is None
    assert "flex" in call["name"]
    assert call["env"]["CANFAR_POOL_FLAVOUR"] == "flex"
    assert call["env"]["CANFAR_POOL_CORES"] == "1"
    assert call["env"]["CANFAR_POOL_RAM_GB"] == "32"
    assert Flavour.in_session_name(base + "-1", layout.session_prefix("alice")).flexible


def test_call_with_retries():
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("busy")
        return "ok"

    assert call_with_retries("x", flaky, retries=3, sleep=lambda _: None) == "ok"
    with pytest.raises(SkahaError, match="failed after 2 attempts"):
        call_with_retries("x", lambda: 1 / 0, retries=2, sleep=lambda _: None)


def test_probe_reports_open_refused_and_greeting():
    listener = probe._Listener(0)
    port = listener.sock.getsockname()[1]
    try:
        result = probe.try_connect("127.0.0.1", port, expect_greeting=True)
        assert result["outcome"] == "open" and result["greeting"] is True
    finally:
        listener.close()
    assert probe.try_connect("127.0.0.1", port, timeout=2)["outcome"] == "refused"


def test_probe_tcp_open():
    listener = probe._Listener(0)
    port = listener.sock.getsockname()[1]
    try:
        assert probe.tcp_open("127.0.0.1", port)
    finally:
        listener.close()
    assert not probe.tcp_open("127.0.0.1", port, timeout=0.5)


def test_probe_worker_role(tmp_path: Path):
    head = probe._Listener(0)
    port = head.sock.getsockname()[1]
    (tmp_path / "head.json").write_text(
        json.dumps({"ip": "127.0.0.1", "port": 0, "targets": [["127.0.0.1", port, True]]})
    )
    thread = threading.Thread(target=probe.run_worker, args=(tmp_path, 20))
    thread.start()
    try:
        assert probe._wait_for(tmp_path / "worker_result.json", 10)
        (tmp_path / "reverse_done").write_text("done\n")
        thread.join(timeout=10)
        assert not thread.is_alive()
        result = json.loads((tmp_path / "worker_result.json").read_text())
        assert result["to_head"][0]["outcome"] == "open"
        assert result["to_head"][0]["greeting"] is True
    finally:
        head.close()
