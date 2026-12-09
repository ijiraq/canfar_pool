"""Registry discovery against saved resource-caps and capabilities documents."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from canfar_pool.layout import PoolLayout, Settings
from canfar_pool.registry import (
    RegistryError,
    parse_resource_caps,
    resolve,
    session_base_url,
)

DATA = Path(__file__).parent / "data"


class FakeOpener:
    def __init__(self, mapping: dict[str, bytes]):
        self.mapping = mapping

    def open(self, url: str, timeout: float = 60.0):
        if url not in self.mapping:
            raise OSError(f"no fixture for {url}")
        return io.BytesIO(self.mapping[url])


def test_parse_resource_caps_reads_skaha_line():
    text = (DATA / "resource-caps.txt").read_text()
    mapping = parse_resource_caps(text)
    assert mapping["ivo://cadc.nrc.ca/skaha"] == "https://ws-uv.canfar.net/skaha/capabilities"


def test_session_base_url_from_live_capabilities():
    from pyvo.io.vosi import parse_capabilities

    caps = parse_capabilities(io.BytesIO((DATA / "skaha-capabilities.xml").read_bytes()))
    assert session_base_url(caps) == "https://ws-uv.canfar.net/skaha/v1"


def test_resolve_happy_path():
    opener = FakeOpener(
        {
            "https://example.test/reg/resource-caps": (DATA / "resource-caps.txt").read_bytes(),
            "https://ws-uv.canfar.net/skaha/capabilities": (DATA / "skaha-capabilities.xml").read_bytes(),
        }
    )
    # Rewrite the fixture's registry URL key by using a custom caps file.
    caps = "ivo://cadc.nrc.ca/skaha = https://ws-uv.canfar.net/skaha/capabilities\n"
    opener.mapping["https://example.test/reg/resource-caps"] = caps.encode()
    url = resolve("https://example.test/reg/resource-caps", "ivo://cadc.nrc.ca/skaha", opener=opener)
    assert url == "https://ws-uv.canfar.net/skaha/v1"


def test_resolve_missing_uri():
    opener = FakeOpener({"https://example.test/reg": b"ivo://other = https://example.test/x\n"})
    with pytest.raises(RegistryError, match="not listed"):
        resolve("https://example.test/reg", "ivo://cadc.nrc.ca/skaha", opener=opener)


def test_resolve_no_certificate_interface():
    # capabilities document with session-1 but only cookie auth
    xml = b"""<?xml version="1.0"?>
<vosi:capabilities xmlns:vosi="http://www.ivoa.net/xml/VOSICapabilities/v1.0"
 xmlns:vs="http://www.ivoa.net/xml/VODataService/v1.1"
 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <capability standardID="http://www.opencadc.org/std/platform#session-1">
    <interface xsi:type="vs:ParamHTTP" role="std" version="1.0">
      <accessURL use="base">https://example.test/skaha/v1/session</accessURL>
      <securityMethod standardID="ivo://ivoa.net/sso#cookie"/>
    </interface>
  </capability>
</vosi:capabilities>
"""
    opener = FakeOpener(
        {
            "https://example.test/reg": b"ivo://cadc.nrc.ca/skaha = https://example.test/caps\n",
            "https://example.test/caps": xml,
        }
    )
    with pytest.raises(RegistryError, match="tls-with-certificate"):
        resolve("https://example.test/reg", "ivo://cadc.nrc.ca/skaha", opener=opener)


def test_ensure_endpoint_falls_back_to_cache(tmp_path: Path, monkeypatch):
    from canfar_pool import head

    layout = PoolLayout(tmp_path)
    settings = Settings(service_user="tester", default_image="img:1")
    layout.save_endpoint("https://cached.example/skaha/v1", source="test")

    def boom(*_a, **_k):
        from canfar_pool.registry import RegistryError

        raise RegistryError("registry down")

    monkeypatch.setattr("canfar_pool.head.resolve", boom)
    url, problems = head.ensure_endpoint(layout, settings)
    assert url == "https://cached.example/skaha/v1"
    assert any("registry unavailable" in p for p in problems)


def test_skaha_client_uses_runtime_credentials(monkeypatch):
    from canfar_pool.skaha import SkahaClient

    captured = {}

    class FakeSession:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.client = type("C", (), {"uses_runtime_credentials": True})()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def fetch(self, kind="headless"):
            return []

    monkeypatch.setattr("canfar.sessions.Session", FakeSession)
    client = SkahaClient(url="https://ws-uv.canfar.net/skaha/v1", certificate="/tmp/cert.pem")
    assert client.list_headless() == []
    assert captured["certificate"] == "/tmp/cert.pem"
    assert captured["url"] == "https://ws-uv.canfar.net/skaha/v1"
    assert captured["timeout"] == 120
