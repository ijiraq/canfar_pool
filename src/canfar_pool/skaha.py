"""Thin wrapper over ``canfar.sessions.Session`` with retries.

The scheduler only needs four operations on Skaha: create headless
sessions, list them, look one up, and delete them.  Keeping them behind
this class lets the scheduler be tested against a fake.

Every request passes the user's proxy certificate and the Skaha base URL
resolved from the registry, so the saved ``canfar login`` record is never
read.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TypeVar

__all__ = ["SessionClient", "SkahaClient", "SkahaError", "call_with_retries"]

_LOG = logging.getLogger(__name__)
_T = TypeVar("_T")


class SkahaError(RuntimeError):
    """A Skaha request failed after all retries."""


class SessionClient(Protocol):
    """What the scheduler needs from Skaha."""

    def create(
        self,
        *,
        name: str,
        image: str,
        cores: int | None,
        ram: int | None,
        cmd: str,
        args: str,
        env: dict[str, str],
        replicas: int = 1,
    ) -> list[str]:
        """Create headless sessions; return the ids Skaha accepted.

        ``cores`` / ``ram`` of `None` omit those fields (Skaha flexible mode).
        """
        ...

    def list_headless(self) -> list[dict[str, Any]]:
        """Return this user's headless sessions (id, name, status)."""
        ...

    def destroy(self, ids: list[str]) -> None:
        """Delete sessions by id."""
        ...


def call_with_retries(
    what: str,
    func: Callable[[], _T],
    retries: int = 3,
    delay: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
) -> _T:
    """Call ``func``, retrying on any exception with a growing delay."""
    last: BaseException | None = None
    for attempt in range(1, retries + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - canfar raises many types
            last = exc
            _LOG.warning("%s failed (attempt %d/%d): %s", what, attempt, retries, exc)
            if attempt < retries:
                sleep(delay * attempt)
    raise SkahaError(f"{what} failed after {retries} attempts: {last}") from last


class SkahaClient:
    """`SessionClient` backed by the ``canfar`` Python client.

    Parameters
    ----------
    url : `str`
        Skaha client base URL (no trailing ``/session``), from the registry.
    certificate : `str` or `Path` or `None`
        Path of the X.509 proxy passed on every request.  Ignored when
        ``token`` is set (shared server mode).
    token : `str` or `None`
        Skaha bearer token.  Takes precedence over ``certificate``.
    http_timeout : `int`
        Seconds before a request to Skaha is abandoned.  Session creates on
        a busy server need more than the library default of 30.
    retries : `int`
        Attempts per request (list and destroy only; create is not retried).
    """

    def __init__(
        self,
        url: str,
        certificate: str | Path | None = None,
        http_timeout: int = 120,
        retries: int = 3,
        token: str | None = None,
    ) -> None:
        self.url = url
        self.token = token.strip() if token else None
        self.certificate = str(Path(certificate).expanduser()) if certificate and not self.token else None
        if not self.token and not self.certificate:
            raise ValueError("SkahaClient requires certificate= or token=")
        self.http_timeout = http_timeout
        self.retries = retries

    def _session(self) -> Any:
        from canfar.sessions import Session

        if self.token:
            return Session(token=self.token, url=self.url, timeout=self.http_timeout)
        return Session(certificate=self.certificate, url=self.url, timeout=self.http_timeout)

    def create(
        self,
        *,
        name: str,
        image: str,
        cores: int | None,
        ram: int | None,
        cmd: str,
        args: str,
        env: dict[str, str],
        replicas: int = 1,
    ) -> list[str]:
        def _create() -> list[str]:
            with self._session() as session:
                return list(
                    session.create(
                        name=name,
                        image=image,
                        cores=cores,
                        ram=ram,
                        kind="headless",
                        cmd=cmd,
                        args=args,
                        env=env,
                        replicas=replicas,
                        errors="raise",
                    )
                )

        # A create is not retried here: a request that timed out may still
        # have been accepted, and retrying would launch the batch twice.
        # The scheduler sees the sessions on its next poll either way.
        return _create()

    def list_headless(self) -> list[dict[str, Any]]:
        def _fetch() -> list[dict[str, Any]]:
            with self._session() as session:
                return list(session.fetch(kind="headless"))

        return call_with_retries("list headless sessions", _fetch, retries=self.retries)

    def destroy(self, ids: list[str]) -> None:
        if not ids:
            return

        def _destroy() -> None:
            with self._session() as session:
                session.destroy(list(ids))

        call_with_retries(f"destroy {len(ids)} session(s)", _destroy, retries=self.retries)
