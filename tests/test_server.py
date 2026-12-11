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
from canfar_pool.ops import prepare, register_user
from canfar_pool.poller import OwnedDemand, PoolState, Slot, owned_job_demand
from canfar_pool.priorities import DEFAULT_EFFECTIVE_PRIORITY, priority_of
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
    store = TokenStore(tmp_path / "registrations", token_dir=tmp_path / "idtokens")
    store.put_certificate("alice", _write_pem(tmp_path / "a.pem"))
    assert store.users_needing_condor_token() == ["alice"]
    store.write_condor_token("alice", "condor-tok")
    assert store.condor_token_path("alice").name == "alice@canfar-shared"
    assert store.find_condor_token("alice") == store.condor_token_path("alice")
    assert store.users_needing_condor_token() == []
    assert store.condor_token_path("alice").read_text().strip() == "condor-tok"
    assert (tmp_path / "idtokens").is_dir()


def test_users_needing_condor_token_ignores_permission_denied(tmp_path: Path, monkeypatch):
    """Python 3.13 Path.is_file re-raises EACCES; submitters hit that on peers' PEMs."""
    from canfar_pool import token_store as ts

    store = TokenStore(tmp_path / "registrations", token_dir=tmp_path / "idtokens")
    store.put_certificate("alice", _write_pem(tmp_path / "a.pem"))
    store.put_certificate("bob", _write_pem(tmp_path / "b.pem"))
    bob_pem = store.certificate_path("bob")

    real_is_file = Path.is_file

    def is_file_deny_bob(self, *args, **kwargs):
        if Path(self).resolve() == bob_pem.resolve():
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file_deny_bob)
    # bob's PEM is invisible; alice still needs a token.
    assert store.users_needing_condor_token() == ["alice"]
    assert ts._is_regular_file(bob_pem) is False


def test_find_condor_token_checks_legacy_secrets_tokens(tmp_path: Path):
    legacy = tmp_path / "secrets" / "tokens.d"
    legacy.mkdir(parents=True)
    (legacy / "alice@canfar-shared").write_text("old-tok\n")
    store = TokenStore(
        tmp_path / "registrations",
        token_dir=tmp_path / "idtokens",
        legacy_token_dirs=(legacy,),
    )
    store.put_certificate("alice", _write_pem(tmp_path / "a.pem"))
    assert store.find_condor_token("alice") == legacy / "alice@canfar-shared"
    assert store.users_needing_condor_token() == []


def test_ops_dir_acl_is_read_write(tmp_path: Path):
    store = TokenStore(tmp_path / "registrations", ops_user="nobody")
    # Named-user entry must be rwx so a non-owner ops process can mint tokens.
    assert any(s.endswith(":rwx") for s in store._ops_dir_acl())


def test_prepare_repairs_existing_condor_credential_modes(tmp_path, monkeypatch):
    layout = PoolLayout(tmp_path / "pool")
    credentials = {
        layout.signing_key: b"original-key",
        layout.service_token: b"original-service-token",
        layout.tokens / "pool.token": b"original-pool-token",
    }
    for path, contents in credentials.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        path.chmod(0o644)
    for directory in (layout.secrets, layout.passwords, layout.tokens):
        directory.chmod(0o755)

    monkeypatch.setattr("canfar_pool.ops.ensure_condor", lambda settings: tmp_path)
    monkeypatch.setattr("canfar_pool.ops.local_ip", lambda: "127.0.0.1")
    prepare(layout, Settings(release_dir=str(tmp_path)))

    for path, contents in credentials.items():
        assert path.read_bytes() == contents
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for directory in (layout.secrets, layout.passwords, layout.tokens):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@pytest.mark.parametrize("existing_var", [False, True])
def test_prepare_restricts_var_write_access(tmp_path, monkeypatch, existing_var):
    layout = PoolLayout(tmp_path / "pool")
    var = layout.root / "var"
    if existing_var:
        var.mkdir(parents=True)
        var.chmod(0o777)

    monkeypatch.setattr("canfar_pool.ops.ensure_condor", lambda settings: tmp_path)
    monkeypatch.setattr("canfar_pool.ops.local_ip", lambda: "127.0.0.1")
    monkeypatch.setattr("canfar_pool.ops.mint_user_condor_token", lambda *args, **kwargs: None)
    previous_umask = os.umask(0o002)
    try:
        prepare(layout, Settings(release_dir=str(tmp_path)))
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(var.stat().st_mode) == 0o755
    assert stat.S_IMODE(layout.registrations_dir.stat().st_mode) & stat.S_IWGRP


def test_register_user_copies_home_pem(tmp_path: Path, monkeypatch):
    layout = PoolLayout(tmp_path / "server")
    settings = Settings()
    layout.save_settings(settings)
    source = _write_pem(tmp_path / "home" / ".ssl" / "cadcproxy.pem")
    monkeypatch.setattr("canfar_pool.ops.default_certificate", lambda: source)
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
    assert loaded.ops_group == "canfar-condor-ops"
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


def test_head_spooling_policy_is_opt_in(tmp_path: Path):
    layout = PoolLayout(tmp_path)
    regular = render_head(layout, Settings(), "127.0.0.1")
    strict = render_head(layout, Settings(require_spool=True, default_image="test/image:v1"), "127.0.0.1")

    assert "SUBMIT_REQUIREMENT_CanfarRequireSpool" not in regular
    assert "CanfarSpooledWorkdir" not in regular
    assert "TARGET.JobUniverse =!= 5 || (TARGET.JobStatus =?= 5 && TARGET.HoldReasonCode =?= 16)" in strict
    assert "condor_submit -spool job.sub" in strict
    assert "CanfarDefaultImage, CanfarLostWorker, CanfarSpooledWorkdir" in strict
    assert "RemoteIwd is undefined\n   COPY Iwd RemoteIwd" in strict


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


def test_condor_tools_find_published_build_without_wrapper_env(tmp_path, monkeypatch):
    from canfar_pool.release import pick_condor_root

    prefix = tmp_path / "install"
    release = prefix / "releases" / "1.0"
    release.mkdir(parents=True)
    condor = prefix / "condor" / "el8"
    master = condor / "sbin" / "condor_master"
    master.parent.mkdir(parents=True)
    master.touch()
    monkeypatch.delenv("CANFAR_POOL_PREFIX", raising=False)
    monkeypatch.delenv("CANFAR_POOL_RELEASE", raising=False)

    assert pick_condor_root(release) == condor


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
    def __init__(self, sessions: list[dict] | None = None):
        self.created = []
        self.destroyed: list[str] = []
        self.certificate = None
        self._sessions = list(sessions or [])

    def create(self, **kwargs):
        self.created.append(kwargs)
        return ["sid-1"]

    def list_headless(self):
        alive = {s["id"] for s in self._sessions if s["id"] not in self.destroyed}
        return [s for s in self._sessions if s["id"] in alive]

    def destroy(self, ids):
        self.destroyed.extend(ids)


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


@pytest.mark.parametrize("session_status", ["Pending", "Running"])
def test_scheduler_counts_sessions_without_registered_slots(tmp_path: Path, session_status):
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
            return [{"id": "sid-pending", "name": name, "status": session_status}]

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
    assert row["unregistered"] == int(session_status == "Running")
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


def test_owner_demand_rows_and_hints():
    from canfar_pool.cli import _owner_demand_rows, _parse_demand_key, _submitter_hints

    key = "aakash05 images.canfar.net/skaha/astroml:latest c1-m1"
    assert _parse_demand_key(key) == (
        "aakash05",
        "images.canfar.net/skaha/astroml:latest",
        "c1-m1",
    )
    demands = {
        key: {"idle": 4, "slots": 0, "starting": 4, "unclaimed": 0, "in_flight": 0},
        "jkavelaars images.canfar.net/lsst/sciplat-lab:latest_daily c1-m3": {
            "idle": 100,
            "slots": 50,
            "starting": 0,
            "unclaimed": 0,
            "in_flight": 0,
        },
    }
    rows = _owner_demand_rows(demands, "aakash05")
    assert len(rows) == 1 and rows[0][2] == "c1-m1"
    hints = _submitter_hints(
        has_token=True,
        proxy_ok=True,
        rows=rows,
        caps={"images.canfar.net/skaha/astroml:latest": 20},
        stale=False,
    )
    assert any("starting" in h for h in hints)

    capped = _submitter_hints(
        has_token=True,
        proxy_ok=True,
        rows=[
            (
                key,
                "images.canfar.net/skaha/astroml:latest",
                "c1-m1",
                {"idle": 4, "slots": 20, "starting": 0, "unclaimed": 0, "in_flight": 0},
            )
        ],
        caps={"images.canfar.net/skaha/astroml:latest": 20},
        stale=False,
    )
    assert any("at cap" in h for h in capped)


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


def test_priority_of_default():
    assert priority_of("nobody", {}) == DEFAULT_EFFECTIVE_PRIORITY
    assert priority_of("alice", {"alice": 12.5}) == 12.5


def _pool_for_retirement(tmp_path, settings, demands):
    layout = PoolLayout(tmp_path / "server")
    layout.save_settings(settings)
    store = layout.token_store(settings)
    clients = {}
    for demand in demands:
        owner = demand.owner
        layout.enable_user_image(owner, demand.image, settings.default_max_workers)
        store.put_certificate(owner, _write_pem(tmp_path / f"{owner}.pem"))
        store.write_condor_token(owner, "tok")
        clients[owner] = _FakeClient()
    return layout, store, clients


def _add_worker(layout, state, client, demand, sid, *, pending=False, activity="Busy"):
    from canfar_pool.image import slug

    name = f"{layout.session_prefix(demand.owner)}{slug(demand.image)}-{demand.flavour.name}-{sid}-1"
    client._sessions.append({"id": sid, "name": name, "status": "Pending" if pending else "Running"})
    if not pending:
        slot_name = f"slot1@{sid}"
        state.slot_owners[slot_name] = demand.owner
        state.slots.append(Slot(
            name=slot_name,
            flavour=demand.flavour,
            image=demand.image,
            session_id=sid,
            worker=name,
            state="Claimed" if activity == "Busy" else "Unclaimed",
            activity=activity,
            retirement_supported=True,
        ))


@pytest.mark.parametrize("soft_drain", [True, False])
def test_cap_retirement_can_wait_for_a_busy_worker(tmp_path, soft_drain):
    settings = Settings(default_max_workers=1, soft_drain=soft_drain)
    demand = OwnedDemand("alice", "img:1", Flavour(1, 2))
    layout, store, clients = _pool_for_retirement(tmp_path, settings, [demand])
    state = PoolState()
    client = clients[demand.owner]
    _add_worker(layout, state, client, demand, "pending", pending=True)
    _add_worker(layout, state, client, demand, "running")
    with ThreadPoolExecutor(max_workers=1) as executor:
        sched = Scheduler(
            layout, settings, _FakePoller(state), store, "https://example.test/skaha/v1",
            client_factory=lambda certificate, owner: clients[owner], executor=executor,
        )
        first = sched.step()
        second = sched.step()
    assert first["drain_reasons"] == (["cap alice running"] if soft_drain else [])
    assert first["sessions"] == second["sessions"] == 2
    assert first["demands"][demand.key]["retiring"] == int(soft_drain)
    assert second["drained"] == 0
    assert not client.destroyed
    assert not (layout.retirement_dir / "pending").exists()


@pytest.mark.parametrize("alice_priority", [100.0, 900.0])
def test_retirement_releases_capacity_to_waiting_user_after_session_exits(tmp_path, alice_priority):
    settings = Settings(max_pool_workers=2)
    alice = OwnedDemand("alice", "science:one", Flavour(1, 2))
    bob = OwnedDemand("bob", "science:two", Flavour(4, 8))
    layout, store, clients = _pool_for_retirement(tmp_path, settings, [alice, bob])
    state = PoolState(idle=Counter({alice: 4, bob: 1}))
    _add_worker(layout, state, clients["alice"], alice, "alice-one")
    _add_worker(layout, state, clients["alice"], alice, "alice-two")

    with ThreadPoolExecutor(max_workers=1) as executor:
        def scheduler():
            return Scheduler(
                layout, settings, _FakePoller(state), store, "https://example.test/skaha/v1",
                client_factory=lambda certificate, owner: clients[owner], executor=executor,
                priorities_fn=lambda: {"alice": alice_priority, "bob": 100.0},
            )

        first = scheduler().step()
        assert first["drain_reasons"] == ["priority alice alice-one"]
        assert first["sessions"] == 2
        assert first["demands"][bob.key]["launched"] == 0
        assert (layout.retirement_dir / "alice-one").read_text() == "alice\n"
        restarted = scheduler()
        second = restarted.step()
        assert second["drained"] == 0
        assert second["demands"][bob.key]["launched"] == 0

        clients["alice"]._sessions.pop(0)
        state.slots.pop(0)
        third = restarted.step()

    assert third["demands"][bob.key]["launched"] == 1
    assert third["demands"][alice.key]["launched"] == 0
    assert not (layout.retirement_dir / "alice-one").exists()
    assert not clients["alice"].created
    assert not clients["alice"].destroyed
    assert clients["bob"].created[0]["image"] == bob.image


def test_retirement_skips_pressure_already_covered_by_a_pending_worker(tmp_path):
    settings = Settings(max_pool_workers=2)
    alice = OwnedDemand("alice", "science:one", Flavour(1, 2))
    bob = OwnedDemand("bob", "science:two", Flavour(4, 8))
    layout, store, clients = _pool_for_retirement(tmp_path, settings, [alice, bob])
    state = PoolState(idle=Counter({bob: 1}))
    _add_worker(layout, state, clients["alice"], alice, "alice-one")
    _add_worker(layout, state, clients["bob"], bob, "bob-pending", pending=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        sched = Scheduler(
            layout, settings, _FakePoller(state), store, "https://example.test/skaha/v1",
            client_factory=lambda certificate, owner: clients[owner], executor=executor,
            priorities_fn=lambda: {"alice": 900.0, "bob": 10.0},
        )
        status = sched.step()
    assert status["drained"] == 0
    assert status["demands"][bob.key]["starting"] == 1
    assert not clients["bob"].created
