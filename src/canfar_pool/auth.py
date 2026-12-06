"""When does the CADC credential that launches sessions run out?

The scheduler creates and deletes sessions with the user's X.509 proxy
certificate file (default ``~/.ssl/cadcproxy.pem``).  On the science
platform that file is refreshed by the operator; the pool never calls
``canfar login``.  Expiry of the file itself is reported by ``status``
and the scheduler log before it bites.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

__all__ = ["DEFAULT_CERTIFICATE", "certificate_expiry"]

DEFAULT_CERTIFICATE = Path.home() / ".ssl" / "cadcproxy.pem"


def certificate_expiry(path: Path | str | None = None) -> datetime | None:
    """Return when the proxy certificate expires.

    Returns
    -------
    expiry : `datetime.datetime` or `None`
        `None` when there is no certificate at ``path`` or it cannot be
        read; the caller reports that as a problem of its own.
    """
    path = Path(path) if path is not None else DEFAULT_CERTIFICATE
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
