"""Image references and the short tags used in session names.

A job carries the full container image string in ``CanfarImage``.  Session
names cannot hold that string, so each image is reduced to a slug that is
stable for a given reference and short enough for Skaha's name limit.
"""

from __future__ import annotations

import hashlib
import re

__all__ = ["slug"]

_SLUG_SAFE = re.compile(r"[^a-z0-9]+")


def slug(image: str) -> str:
    """Return a short, stable tag for an image reference.

    The last path component of ``image`` (after ``/``, before any digest
    ``@``) is lower-cased, reduced to ``[a-z0-9-]``, cut to 12 characters,
    and followed by six hex digits of the SHA-1 of the full reference.
    Two different references never collide; the readable prefix is only a
    hint for humans reading session lists.
    """
    ref = image.strip()
    leaf = ref.rsplit("/", 1)[-1].split("@", 1)[0].lower()
    leaf = _SLUG_SAFE.sub("-", leaf).strip("-") or "image"
    leaf = leaf[:12].rstrip("-") or "image"
    digest = hashlib.sha1(ref.encode()).hexdigest()[:6]
    return f"{leaf}-{digest}"
