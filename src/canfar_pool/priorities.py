"""Condor EffectivePriority helpers for soft drain.

Lower EffectivePriority is better (HTCondor accountant). Missing users get
``DEFAULT_EFFECTIVE_PRIORITY`` so new submitters are treated as neutral.
"""

from __future__ import annotations

import logging
import subprocess
from typing import Callable

__all__ = ["DEFAULT_EFFECTIVE_PRIORITY", "effective_priorities", "priority_of"]

_LOG = logging.getLogger(__name__)

DEFAULT_EFFECTIVE_PRIORITY = 500.0


def effective_priorities(
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, float]:
    """Return ``{unix_user: EffectivePriority}`` for pool submitters.

    Tries ``htcondor2`` negotiator priorities first; falls back to parsing
    ``condor_userprio -allusers``. Keys are bare Unix names (strip ``@domain``).
    """
    try:
        return _from_htcondor2()
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("htcondor2 priorities unavailable: %s", exc)
    try:
        return _from_userprio(runner or subprocess.run)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("cannot read Condor EffectivePriority: %s", exc)
        return {}


def _bare_user(name: str) -> str:
    return name.split("@", 1)[0].strip()


def _from_htcondor2() -> dict[str, float]:
    import htcondor2

    out: dict[str, float] = {}
    nego = htcondor2.Negotiator()
    # getPriorities(True) → accountant ads with Name / Priority / EffectivePriority.
    for ad in nego.getPriorities(True):
        user = _bare_user(str(ad.get("Name") or ad.get("AccountingGroup") or ""))
        if not user:
            continue
        raw = ad.get("EffectivePriority", ad.get("Priority"))
        try:
            out[user] = float(raw)
        except (TypeError, ValueError):
            continue
    return out


def _from_userprio(run: Callable[..., subprocess.CompletedProcess[str]]) -> dict[str, float]:
    """Parse ``condor_userprio -allusers`` table (EffectivePriority column)."""
    result = run(
        ["condor_userprio", "-allusers"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"condor_userprio exit {result.returncode}")
    out: dict[str, float] = {}
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("Last ") or line.startswith("User Name"):
            continue
        if line.startswith("-") or line.startswith("Number of"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        user = _bare_user(parts[0])
        try:
            out[user] = float(parts[1])
        except ValueError:
            continue
    return out


def priority_of(user: str, priorities: dict[str, float]) -> float:
    """EffectivePriority for ``user``, or the neutral default."""
    return float(priorities.get(user, DEFAULT_EFFECTIVE_PRIORITY))
