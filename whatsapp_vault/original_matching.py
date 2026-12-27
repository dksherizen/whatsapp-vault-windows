"""Evidence for pairing current WhatsApp references with files in an older backup."""

from __future__ import annotations

import math
import plistlib
from dataclasses import dataclass, field
from typing import Any
from xml.parsers.expat import ExpatError

# A file ID identifies a *path*. On its own it says nothing about which
# message owned those bytes at the time of a different backup.
_Link = tuple[str, str, float, int | None, str | None, int | None]
_Check = tuple[int, bytes]


def _apple_metadata(data: dict) -> _Check:
    """Read original size and optional digest, including NSKeyedArchiver references."""
    objects = data.get("$objects", [])

    def dereference(item):
        if isinstance(item, plistlib.UID):
            return objects[item.data]
        return item

    root = dereference(data.get("$top", {}).get("root", data))
    if root is data and objects:
        # Some manifests omit $top and just store a single file record.
        records = [item for item in objects if isinstance(item, dict) and ("Size" in item or "Digest" in item)]
        if len(records) > 1:
            raise ValueError
        if records:
            root = records[0]
    if not isinstance(root, dict):
        raise TypeError
    size = root.get("Size", 0)
    if type(size) is not int or size < 0:
        raise ValueError
    digest = root.get("Digest")
    if digest is None or digest == plistlib.UID(0):
        return size, b""
    digest = dereference(digest)
    if isinstance(digest, dict):
        digest = dereference(digest.get("NS.data"))
    if not isinstance(digest, bytes) or len(digest) not in (20, 32):
        raise ValueError
    return size, digest


@dataclass
class References:
    """Group message identities by normalized media path without retaining text."""

    links: dict[str, set[_Link]] = field(default_factory=dict)
    rejected: set[str] = field(default_factory=set)
    sizes: dict[str, int] = field(default_factory=dict)
    checks: dict[str, _Check] = field(default_factory=dict)
    _seen: dict[tuple[str, str], str] = field(default_factory=dict)

    def record(
        self, tail: str, jid: str, stanza: Any, sent: Any, direction: Any, sender: Any, kind: Any, size: Any,
    ) -> None:
        if (not jid or not isinstance(stanza, str) or not stanza.strip()
                or type(sent) not in (float, int) or not math.isfinite(sent) or sent <= 0
                or direction not in (None, 0, 1) or (sender is not None and not isinstance(sender, str))
                or (kind is not None and type(kind) is not int)):
            self.rejected.add(tail)
            return
        key = (jid, stanza)
        if key in self._seen:
            # Multiple files for a single message ID are ambiguous even if
            # they share a timestamp or a similar display name.
            self.rejected.update((self._seen[key], tail))
            return
        self._seen[key] = tail
        self.links.setdefault(tail, set()).add((jid, stanza, sent, direction, sender, kind))
        if type(size) is int and size > 0 and self.sizes.setdefault(tail, size) != size:
            self.rejected.add(tail)

    def matches(self, other: References, tail: str) -> bool:
        return bool(
            tail and tail not in self.rejected and tail not in other.rejected
            and self.links.get(tail) and self.links[tail] <= other.links.get(tail, set())
        )

    def file_check(self, tail: str, fid: str, size: int, blob: bytes | None) -> int | None:
        """Require agreement on the original size. Never equate ciphertext length with plaintext."""
        digest = b""
        sizes = {size, self.sizes.get(tail, 0)} - {0}
        if blob is not None:
            try:
                meta = plistlib.loads(blob)
                if not isinstance(meta, dict):
                    return None
                length, digest = _apple_metadata(meta)
                if length:
                    sizes.add(length)
            except (ValueError, TypeError, LookupError, OverflowError, AttributeError, ExpatError, RecursionError):
                return None
        if len(sizes) != 1:
            return None
        length = sizes.pop()
        self.checks[fid] = (length, digest)
        return length

    def common_check(self, other: References, fid: str) -> _Check | None:
        if not fid or fid not in self.checks or fid not in other.checks:
            return None
        size, digest = self.checks[fid]
        other_size, other_digest = other.checks[fid]
        if size != other_size or (digest and other_digest and digest != other_digest):
            return None
        return size, digest or other_digest
