"""canfar-pool units (no live Condor / Skaha)."""

from __future__ import annotations

import getpass
import os
import stat
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from canfar_pool.cli import build_parser, main
from canfar_pool.condor_config import (
    render_head,
    render_scheduler_env,
    render_worker,
    write_configs,
)
from canfar_pool.flavour import Flavour
from canfar_pool.layout import PoolLayout, Settings, pool_dir_from_env
from canfar_pool.ops import register_user
from canfar_pool.poller import OwnedDemand, PoolState, owned_job_demand
from canfar_pool.scheduler import Scheduler
from canfar_pool.token_store import (
    CERTIFICATE_NAME,
    CONDOR_TOKEN_NAME,
    TokenStore,
    TokenStoreError,
    ensure_registrations_parent,
)


def _write_pem(path: Path, *, valid_hours: float = 48.0) -> Path:
    """Write a short-lived self-signed PEM for registration tests."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    not_before = now - timedelta(minutes=1)
    not_after = now + timedelta(hours=valid_hours)
    if valid_hours < 0:
        not_before = now + timedelta(hours=valid_hours) - timedelta(hours=1)
        not_after = now + timedelta(hours=valid_hours)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "canfar-pool-test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .sign(key, hashes.SHA256())
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return path


def test_token_store_round_trip(tmp_path: Path):
    store = TokenStore(tmp_path / "registrations")
    source = _write_pem(tmp_path / "source.pem")
    record = store.put_certificate("alice", source)
    assert not record.expired
    assert store.path_for("alice") == store.user_dir("alice") / CERTIFICATE_NAME
    loaded = store.get("alice")
    assert loaded is not None
    assert loaded.certificate == store.certificate_path("alice")
    assert loaded.user == "alice"
    assert store.list_users() == ["alice"]
    store.delete("alice")
    assert store.get("alice") is None


def test_token_store_removes_legacy_skaha_json(tmp_path: Path):
    store = TokenStore(tmp_path / "registrations")
    store.ensure_user_dir("alice")
    legacy = store.user_dir("alice") / "skaha.json"
    legacy.write_text('{"user": "bob", "token": "tok", "expires_at": 9999999999}\n')
    store.put_certificate("alice", _write_pem(tmp_path / "a.pem"))
    assert not legacy.exists()
    loaded = store.get("alice")
    assert loaded is not None
    assert loaded.user == "alice"


def test_token_store_rejects_bad_user(tmp_path: Path):
    store = TokenStore(tmp_path / "tokens")
    with pytest.raises(TokenStoreError):
        store.put_certificate("../evil", _write_pem(tmp_path / "x.pem"))


def test_registrations_parent_is_sticky(tmp_path: Path):
    root = tmp_path / "registrations"
    ensure_registrations_parent(root)
    mode = root.stat().st_mode
    assert mode & stat.S_ISVTX
    assert mode & 0o770 == 0o770


def test_ensure_user_dir_ok_when_parent_chmod_denied(tmp_path: Path, monkeypatch):
    """Submitters must create $USER/ even when they cannot chmod the ops-owned parent."""
    root = tmp_path / "registrations"
    ensure_registrations_parent(root)
    store = TokenStore(root, ops_user="nobody")

    real_chmod = os.chmod

    def chmod_deny_parent(path, mode, **kwargs):
        if Path(path).resolve() == root.resolve():
            raise PermissionError("denied")
        return real_chmod(path, mode, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod_deny_parent)
    directory = store.ensure_user_dir("alice")
    assert directory.is_dir()
    assert directory.stat().st_mode & 0o700 == 0o700


def test_users_needing_condor_token(tmp_path: Path):
    store = TokenStore(tmp_path / "registrations")
    store.put_certificate("alice", _write_pem(tmp_path / "a.pem"))
    assert store.users_needing_condor_token() == ["alice"]
    store.write_condor_token("alice", "condor-tok")
    assert store.condor_token_path("alice").name == CONDOR_TOKEN_NAME
    assert store.users_needing_condor_token() == []


def test_register_user_copies_home_pem(tmp_path: Path, monkeypatch):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings()
    layout.save_settings(settings)
    source = _write_pem(tmp_path / "home" / ".ssl" / "cadcproxy.pem")
    monkeypatch.setattr("canfar_pool.ops.DEFAULT_CERTIFICATE", source)
    path = register_user(layout, settings)
    login = getpass.getuser()
    assert path == layout.token_store(settings).path_for(login)
    assert path.read_bytes() == source.read_bytes()
    assert layout.token_store(settings).get(login) is not None
    assert layout.token_store(settings).users_needing_condor_token() == [login]


def test_settings_round_trip(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings(service_user="svc", default_max_workers=7)
    layout.save_settings(settings)
    assert layout.settings_file.exists()
    loaded = layout.load_settings()
    assert loaded.service_user == "svc"
    assert loaded.default_max_workers == 7
    assert loaded.user_identity("bob") == "bob@canfar-shared"
    assert loaded.ops_group == "canfar-pool-ops"
    assert loaded.submitters_group == "skaha-users"


def test_settings_load_legacy_server_json(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    layout.etc.mkdir(parents=True)
    layout.legacy_settings_file.write_text('{"service_user": "legacy", "port": 9700}\n')
    loaded = layout.load_settings()
    assert loaded.service_user == "legacy"
    assert loaded.port == 9700
    layout.save_settings(loaded)
    assert layout.settings_file.exists()


def test_pool_dir_from_env_prefers_canfar_pool_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CANFAR_POOL_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("CANFAR_SHARED_POOL_DIR", str(tmp_path / "b"))
    assert pool_dir_from_env() == tmp_path / "a"
    monkeypatch.delenv("CANFAR_POOL_DIR")
    assert pool_dir_from_env() == tmp_path / "b"


def test_condor_allows_domain_users(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings(service_user="svc")
    head = render_head(layout, settings, "10.0.0.1", scheduler=False)
    assert "ALLOW_WRITE = svc@canfar-shared, *@canfar-shared" in head
    assert "CANFAR_POOL_SCHEDULER" not in head
    worker = render_worker(layout, settings)
    assert 'CanfarPool = "shared"' in worker
    assert "TARGET.Owner == MY.CanfarOwner" in worker


def test_head_sets_default_canfar_image_transform(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings(
        service_user="svc",
        default_image="images.canfar.net/lsst/sciplat-lab:20261107",
    )
    head = render_head(layout, settings, "10.0.0.1", scheduler=False)
    assert "JOB_TRANSFORM_CanfarDefaultImage" in head
    assert "images.canfar.net/lsst/sciplat-lab:20261107" in head
    assert "JOB_TRANSFORM_CanfarLostWorker" in head


def test_scheduler_env_includes_htcondor_pythonpath(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings(release_dir=str(tmp_path / "release"))
    text = render_scheduler_env(layout, settings)
    assert "PYTHONPATH=" in text
    assert "/lib/python3" in text
    assert "CANFAR_POOL_DIR=" in text
    assert str(layout.head_config) in text
    write_configs(layout, settings, "127.0.0.1", scheduler=False)
    assert "PYTHONPATH=" in layout.scheduler_env_file.read_text()


def test_user_caps_auto_path(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    layout.enable_user_image("alice", "img:1", 11)
    assert layout.load_user_caps("alice") == {"img:1": 11}


class _Ad(dict):
    def eval(self, attr: str):
        return self.get(attr)


def test_owned_job_demand():
    ad = _Ad(Owner="alice", CanfarImage="img:1", RequestCpus=2, RequestMemory=4096)
    demand = owned_job_demand(ad)
    assert demand == OwnedDemand("alice", "img:1", Flavour(2, 4))


class _FakePoller:
    def __init__(self, state: PoolState):
        self.state = state

    def poll(self) -> PoolState:
        return self.state


class _FakeClient:
    def __init__(self):
        self.created = []
        self.certificate = None

    def create(self, **kwargs):
        self.created.append(kwargs)
        return ["sid-1"]

    def list_headless(self):
        return []

    def destroy(self, ids):
        pass


def test_scheduler_auto_enables_and_launches(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings(default_max_workers=5, max_new_per_cycle=10)
    layout.save_settings(settings)
    store = layout.token_store(settings)
    store.put_certificate("alice", _write_pem(tmp_path / "alice.pem"))
    store.write_condor_token("alice", "already-minted")

    demand = OwnedDemand("alice", "img:new", Flavour(1, 1))
    state = PoolState(idle=Counter({demand: 2}))
    client = _FakeClient()
    held: list[tuple[str, str]] = []
    minted: list[str] = []
    seen_certs: list[Path] = []

    def factory(certificate: Path, owner: str) -> _FakeClient:
        seen_certs.append(certificate)
        client.certificate = certificate
        return client

    sched = Scheduler(
        layout,
        settings,
        _FakePoller(state),
        store,
        skaha_url="https://example.test/skaha/v1",
        client_factory=factory,
        hold_jobs=lambda owner, reason: held.append((owner, reason)) or 0,
        mint_condor_token=lambda user: minted.append(user) or store.write_condor_token(user, "x"),
        executor=ThreadPoolExecutor(max_workers=1),
    )
    status = sched.step()
    sched.executor.shutdown(wait=True)
    assert layout.load_user_caps("alice").get("img:new") == 5
    assert client.created
    assert status["demands"][demand.key]["launched"] == 2
    assert held == []
    assert minted == []
    assert seen_certs
    assert all(p == store.certificate_path("alice") for p in seen_certs)


def test_scheduler_lists_pending_sessions_without_flavour_error(tmp_path: Path):
    """Regression: _list_sessions must import Flavour (NameError broke scale-up)."""
    from canfar_pool.image import slug

    layout = PoolLayout(tmp_path / "server")
    settings = Settings(default_max_workers=5, max_new_per_cycle=10)
    layout.save_settings(settings)
    image = "images.canfar.net/lsst/sciplat-lab:latest_daily"
    layout.enable_user_image("alice", image, 5)
    store = layout.token_store(settings)
    store.put_certificate("alice", _write_pem(tmp_path / "alice.pem"))
    store.write_condor_token("alice", "already-minted")

    prefix = layout.session_prefix("alice")
    name = f"{prefix}{slug(image)}-c1-m4-abc123-1"
    demand = OwnedDemand("alice", image, Flavour(1, 4))
    state = PoolState(idle=Counter({demand: 3}))

    class ListingClient(_FakeClient):
        def list_headless(self):
            return [{"id": "sid-pending", "name": name, "status": "Pending"}]

    client = ListingClient()

    sched = Scheduler(
        layout,
        settings,
        _FakePoller(state),
        store,
        skaha_url="https://example.test/skaha/v1",
        client_factory=lambda certificate, owner: client,
        hold_jobs=lambda owner, reason: 0,
        mint_condor_token=lambda user: store.write_condor_token(user, "x"),
        executor=ThreadPoolExecutor(max_workers=1),
    )
    status = sched.step()
    sched.executor.shutdown(wait=True)

    problems = status.get("problems") or []
    assert not any("cannot list Skaha sessions" in p for p in problems)
    assert not any("Flavour" in p for p in problems)
    row = status["demands"][demand.key]
    assert row["starting"] == 1
    # 3 idle - 1 starting => launch 2 (under cap and max_new_per_cycle).
    assert row["launched"] == 2
    assert status["sessions"] >= 1


def test_scheduler_mints_condor_as_dirname(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings()
    layout.save_settings(settings)
    store = layout.token_store(settings)
    store.put_certificate("carol", _write_pem(tmp_path / "carol.pem"))
    minted: list[str] = []

    def fake_mint(user: str) -> Path:
        minted.append(user)
        return store.write_condor_token(user, f"idtoken-for-{user}")

    sched = Scheduler(
        layout,
        settings,
        _FakePoller(PoolState()),
        store,
        skaha_url="https://example.test/skaha/v1",
        client_factory=lambda certificate, owner: _FakeClient(),
        hold_jobs=lambda owner, reason: 0,
        mint_condor_token=fake_mint,
    )
    status = sched.step()
    assert minted == ["carol"]
    assert status["minted_condor"] == ["carol"]
    assert store.condor_token_path("carol").is_file()


def test_scheduler_holds_when_cert_missing(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings(hold_on_expired_token=True)
    layout.save_settings(settings)
    demand = OwnedDemand("bob", "img:1", Flavour(1, 1))
    state = PoolState(idle=Counter({demand: 1}))
    held: list[tuple[str, str]] = []
    sched = Scheduler(
        layout,
        settings,
        _FakePoller(state),
        layout.token_store(settings),
        skaha_url="https://example.test/skaha/v1",
        client_factory=lambda certificate, owner: _FakeClient(),
        hold_jobs=lambda owner, reason: held.append((owner, reason)) or 1,
        mint_condor_token=lambda user: Path("/dev/null"),
    )
    status = sched.step()
    assert held and held[0][0] == "bob"
    assert any("no registered certificate" in p for p in status["problems"])


def test_scheduler_holds_when_cert_expired(tmp_path: Path):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings(hold_on_expired_token=True)
    layout.save_settings(settings)
    store = layout.token_store(settings)
    store.put_certificate("bob", _write_pem(tmp_path / "expired.pem", valid_hours=-1))
    demand = OwnedDemand("bob", "img:1", Flavour(1, 1))
    state = PoolState(idle=Counter({demand: 1}))
    held: list[tuple[str, str]] = []
    sched = Scheduler(
        layout,
        settings,
        _FakePoller(state),
        store,
        skaha_url="https://example.test/skaha/v1",
        client_factory=lambda certificate, owner: _FakeClient(),
        hold_jobs=lambda owner, reason: held.append((owner, reason)) or 1,
        mint_condor_token=lambda user: Path("/dev/null"),
    )
    status = sched.step()
    assert held and held[0][0] == "bob"
    assert any("CADC certificate expired" in p for p in status["problems"])


def test_cli_flat_commands():
    parser = build_parser()
    args = parser.parse_args(["status", "--pool-dir", "/tmp/x"])
    assert args.func.__name__ == "_cmd_status"
    for name in ("init", "start", "stop", "restart", "status", "register", "env"):
        assert parser.parse_args([name, "--pool-dir", "/tmp/x"]).command == name
    with pytest.raises(SystemExit):
        parser.parse_args(["shared", "status"])


def test_cli_register_rejects_other_user(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("CANFAR_POOL_DIR", str(tmp_path / "srv"))
    layout = PoolLayout(tmp_path / "srv")
    layout.save_settings(Settings())
    cert = _write_pem(tmp_path / "c.pem")
    other = "not_" + getpass.getuser()
    rc = main(
        [
            "register",
            "--pool-dir",
            str(layout.root),
            "--user",
            other,
            "--certificate",
            str(cert),
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "always the login name" in err


def test_cli_register_copies_certificate(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("CANFAR_POOL_DIR", str(tmp_path / "srv"))
    layout = PoolLayout(tmp_path / "srv")
    layout.save_settings(Settings())
    cert = _write_pem(tmp_path / "c.pem")
    rc = main(
        [
            "register",
            "--pool-dir",
            str(layout.root),
            "--certificate",
            str(cert),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "registered CADC certificate" in out
    login = getpass.getuser()
    stored = layout.token_store(layout.load_settings()).certificate_path(login)
    assert stored.is_file()
    assert stored.read_bytes() == cert.read_bytes()


def test_cli_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CANFAR_POOL_DIR", str(tmp_path / "srv"))
    layout = PoolLayout(tmp_path / "srv")
    layout.save_settings(Settings())
    write_configs(layout, layout.load_settings(), "127.0.0.1", scheduler=False)
    assert main(["env", "--pool-dir", str(layout.root)]) == 0
