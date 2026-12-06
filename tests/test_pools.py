"""Pool registry and list/restart helpers."""

from __future__ import annotations

import json
from pathlib import Path

from canfar_pool.layout import PoolLayout, Settings
from canfar_pool.pools import describe, list_pools, mark_stopped, register, registry_dir


def test_register_and_list(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CANFAR_POOL_REGISTRY", str(tmp_path / "registry"))
    layout = PoolLayout(tmp_path / "pool")
    settings = Settings(user="alice", default_image="img:1", images={"img:1": 3})
    layout.save_settings(settings)
    layout.head_addr.write_text("10.0.0.1:9618\n")

    record = register(layout, settings, state="running")
    assert record.pool4 == layout.pool4
    assert (registry_dir() / f"alice-{layout.pool4}.json").is_file()

    rows = list_pools()
    assert len(rows) == 1
    assert rows[0].path == str(layout.root.resolve())
    assert rows[0].default_image == "img:1"
    assert rows[0].images == {"img:1": 3}


def test_mark_stopped_updates_state(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CANFAR_POOL_REGISTRY", str(tmp_path / "registry"))
    layout = PoolLayout(tmp_path / "pool")
    settings = Settings(user="bob", default_image="img:1", images={"img:1": 1})
    layout.save_settings(settings)
    register(layout, settings, state="running_here")
    stopped = mark_stopped(layout, settings)
    assert stopped is not None
    assert stopped.state == "stopped"
    data = json.loads((registry_dir() / f"bob-{layout.pool4}.json").read_text())
    assert data["state"] == "stopped"


def test_describe_unreachable_when_addr_dead(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CANFAR_POOL_REGISTRY", str(tmp_path / "registry"))
    layout = PoolLayout(tmp_path / "pool")
    settings = Settings(user="carol", default_image="img:1", images={"img:1": 1})
    layout.save_settings(settings)
    layout.head_addr.write_text("127.0.0.1:1\n")  # nothing listening
    record = describe(layout)
    assert record.state == "unreachable"
    assert record.head_addr == "127.0.0.1:1"


def test_list_mine_filters(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CANFAR_POOL_REGISTRY", str(tmp_path / "registry"))
    for user in ("alice", "other"):
        layout = PoolLayout(tmp_path / user)
        settings = Settings(user=user, default_image="img:1", images={"img:1": 1})
        layout.save_settings(settings)
        register(layout, settings)
    monkeypatch.setattr("canfar_pool.pools.getpass.getuser", lambda: "alice")
    mine = list_pools(mine=True)
    assert [r.user for r in mine] == ["alice"]


def test_restart_cli_requires_existing_pool(tmp_path: Path):
    from canfar_pool.cli import main

    assert main(["--pool-dir", str(tmp_path / "missing"), "restart"]) == 1
