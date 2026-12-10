"""When does the CADC credential that launches sessions run out?

Client commands (``status``, ``register`` source) always use the login
user's ``~/.ssl/cadcproxy.pem``.  The scheduler alone reads the copy under
``var/registrations/<user>/`` so it can launch Skaha sessions for other
owners whose homes are not ops-readable.  Expiry for the current user is
reported by ``status`` from the home path.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

__all__ = ["DEFAULT_CERTIFICATE", "certificate_expiry", "default_certificate"]


def default_certificate() -> Path:
    """Return ``$HOME/.ssl/cadcproxy.pem`` for the current process user."""
    return Path.home() / ".ssl" / "cadcproxy.pem"


# Resolved at import for callers that still import the name; prefer
# :func:`default_certificate` so a changed ``HOME`` is honoured.
DEFAULT_CERTIFICATE = default_certificate()


def certificate_expiry(path: Path | str | None = None) -> datetime | None:
    """Return when the proxy certificate expires.

    Returns
    -------
    expiry : `datetime.datetime` or `None`
        `None` when there is no certificate at ``path`` or it cannot be
        read; the caller reports that as a problem of its own.
    """
    path = Path(path) if path is not None else default_certificate()
    try:
        data = path.read_bytes()
    except OSError:
        return None
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(data)
    except Exception:  # noqa: BLE001 - unreadable is reported as missing
        return None
    try:
        return cert.not_valid_after_utc
    except AttributeError:
        return cert.not_valid_after.replace(tzinfo=UTC)
