"""Find the Skaha session endpoint through the IVOA registry.

``https://www.canfar.net/reg/resource-caps`` is a plain-text
``URI = URL`` file.  pyVO does not read that format, so the lookup is a
plain HTTP GET.  The capabilities document the entry points at is VOSI
and is parsed with ``pyvo.io.vosi.parse_capabilities``.
"""

from __future__ import annotations

import io
import logging
import urllib.error
import urllib.request
from typing import Any

__all__ = [
    "DEFAULT_REGISTRY_URL",
    "DEFAULT_SKAHA_URI",
    "RegistryError",
    "SESSION_CAPABILITY",
    "TLS_CERTIFICATE",
    "parse_resource_caps",
    "resolve",
    "session_base_url",
]

_LOG = logging.getLogger(__name__)

DEFAULT_REGISTRY_URL = "https://www.canfar.net/reg/resource-caps"
DEFAULT_SKAHA_URI = "ivo://cadc.nrc.ca/skaha"
SESSION_CAPABILITY = "http://www.opencadc.org/std/platform#session-1"
TLS_CERTIFICATE = "ivo://ivoa.net/sso#tls-with-certificate"


class RegistryError(RuntimeError):
    """The Skaha endpoint could not be resolved from the registry."""


def parse_resource_caps(text: str) -> dict[str, str]:
    """Return ``{uri: capabilities_url}`` from a resource-caps document."""
    found: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        uri, _, url = line.partition("=")
        uri, url = uri.strip(), url.strip()
        if uri and url:
            found[uri] = url
    return found


def _access_url(interface: Any) -> str | None:
    urls = getattr(interface, "accessurls", None) or getattr(interface, "access_urls", None) or []
    for entry in urls:
        content = getattr(entry, "content", None)
        if content:
            return str(content).rstrip("/")
        text = str(entry)
        if "http" in text:
            # ``str(AccessURL)`` wraps the URL; prefer .content above.
            start = text.find("http")
            end = text.find("<", start)
            return (text[start:] if end < 0 else text[start:end]).rstrip("/")
    return None


def _security_ids(interface: Any) -> list[str]:
    methods = (
        getattr(interface, "securitymethods", None)
        or getattr(interface, "security_methods", None)
        or []
    )
    out: list[str] = []
    for method in methods:
        sid = getattr(method, "standardid", None) or getattr(method, "standard_id", None) or method
        out.append(str(sid))
    return out


def session_base_url(capabilities: Any) -> str:
    """Return the canfar-client base URL from a parsed capabilities document.

    Picks the ``session-1`` capability whose interface accepts a client
    certificate, then strips a trailing ``/session`` so the result is the
    ``url=`` argument ``canfar.sessions.Session`` expects
    (today ``https://ws-uv.canfar.net/skaha/v1``).
    """
    for capability in capabilities:
        standard_id = getattr(capability, "standardid", None) or getattr(capability, "standardId", None)
        if str(standard_id) != SESSION_CAPABILITY:
            continue
        for interface in getattr(capability, "interfaces", []) or []:
            if TLS_CERTIFICATE not in _security_ids(interface):
                continue
            url = _access_url(interface)
            if not url:
                continue
            if url.endswith("/session"):
                url = url[: -len("/session")]
            if not url:
                raise RegistryError("session capability has an empty access URL")
            return url
    raise RegistryError(
        f"no {SESSION_CAPABILITY} interface accepting {TLS_CERTIFICATE} in the capabilities document"
    )


def resolve(
    registry_url: str = DEFAULT_REGISTRY_URL,
    resource_uri: str = DEFAULT_SKAHA_URI,
    *,
    timeout: float = 60.0,
    opener: Any = None,
) -> str:
    """Return the Skaha client base URL for ``resource_uri``.

    Parameters
    ----------
    registry_url : `str`
        URL of a resource-caps text file.
    resource_uri : `str`
        IVOA identifier of the Skaha service.
    timeout : `float`
        Seconds for each HTTP GET.
    opener : optional
        Object with a ``.open(url, timeout=...)`` method; defaults to
        ``urllib.request``.  Tests pass a fake.
    """
    open_url = opener.open if opener is not None else urllib.request.urlopen
    try:
        with open_url(registry_url, timeout=timeout) as response:
            caps_text = response.read().decode()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RegistryError(f"cannot read registry {registry_url}: {exc}") from exc

    mapping = parse_resource_caps(caps_text)
    capabilities_url = mapping.get(resource_uri)
    if not capabilities_url:
        raise RegistryError(f"{resource_uri} is not listed in {registry_url}")

    try:
        with open_url(capabilities_url, timeout=timeout) as response:
            capabilities_xml = response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RegistryError(f"cannot read capabilities {capabilities_url}: {exc}") from exc

    from pyvo.io.vosi import parse_capabilities

    try:
        capabilities = parse_capabilities(io.BytesIO(capabilities_xml))
    except Exception as exc:  # noqa: BLE001 - pyvo raises several types
        raise RegistryError(f"cannot parse capabilities from {capabilities_url}: {exc}") from exc

    url = session_base_url(capabilities)
    _LOG.info("resolved %s -> %s", resource_uri, url)
    return url
