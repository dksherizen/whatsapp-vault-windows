"""Private, reproducible checks for reusing live archive pages.

The shared directory and its manifest are untrusted. A receipt in the private
vault binds an ordered source projection to its exact generated files. Verify
the bytes of those files separately before reusing them. No message, path or
source fingerprint is added to the shared manifest.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from . import __version__


@dataclass
class _Group:
    inputs: Any = field(default_factory=hashlib.sha256)
    paths: list[str] = field(default_factory=list)
    first: float = 0
    last: float = 0
    count: int = 0

    def receipt(self, hashes: dict[str, str]) -> str:
        # Use only paths derived from the current snapshot. Never follow a
        # path supplied by a previous state file or a different machine.
        digest = self.inputs.copy()
        for path in self.paths:
            value = hashes.get(path)
            if not isinstance(value, str) or len(value) != 64 or not value.isascii():
                return ""
            digest.update(path.encode())
            digest.update(b"\x00" + value.encode())
        return digest.hexdigest()


class ArchiveReuse:
    def __init__(self, saved: str, previous: dict[str, str], filtered: bool) -> None:
        self._saved = set(saved.splitlines()) if previous else set()
        self._previous = previous
        self._format = f"live-pages-v1:{__version__}:{filtered}\n".encode()
        self.months: dict[str, _Group] = {}
        self.media: dict[int, _Group] = {}
        self.reused: dict[str, str] = {}
        self.months_reused = 0
        self.messages_reused = 0

    @property
    def reviewing(self) -> bool:
        return bool(self._saved)

    def observe(self, month: str, month_file: str, chat: dict, message: dict) -> None:
        """Include every SQL column, including the resolved reply and enrichment.

        SQLite returns only scalar Python values. A tuple representation with
        escaped newlines preserves field types and boundaries. A change in the
        query column order or Python representation safely causes a rebuild.
        """
        record = repr(tuple(message.values())).encode() + b"\n"
        group = self.months.get(month)
        if group is None:
            group = self.months[month] = _Group(paths=[month_file], first=message["timestamp"])
            group.inputs.update(self._format)
        if month not in chat["months"]:
            group.paths.extend((f"{chat['folder_path']}/{month}.csv", f"Chats/{chat['slug']}/{month}.md"))
            group.inputs.update(_chat_identity(chat))
        group.last = message["timestamp"]
        group.count += 1
        group.inputs.update(record)
        if message["media_sha256"]:
            cid = chat["chat_id"]
            media = self.media.get(cid)
            if media is None:
                media = self.media[cid] = _Group(paths=[f"Chats/{chat['slug']}/Media.md"])
                media.inputs.update(self._format + _chat_identity(chat))
            media.inputs.update(record)

    def _reuse(self, group: _Group) -> bool:
        signature = group.receipt(self._previous)
        if not signature or signature not in self._saved:
            return False
        self.reused.update((path, self._previous[path]) for path in group.paths)
        return True

    def changed(self) -> tuple[list[tuple[float, float]], set[int]]:
        """Return inclusive timestamp ranges and independent per-chat media indexes."""
        ranges = []
        for group in self.months.values():
            if self._reuse(group):
                self.months_reused += 1
                self.messages_reused += group.count
            else:
                ranges.append((group.first, group.last))
        return ranges, {cid for cid, group in self.media.items() if not self._reuse(group)}

    def receipts(self, hashes: dict[str, str]) -> str:
        values = [g.receipt(hashes) for groups in (self.months, self.media) for g in groups.values()]
        if not all(values):
            raise RuntimeError("Some generated archive pages are missing. Refresh the archive again.")
        return "\n".join(sorted(values))


def _chat_identity(chat: dict) -> bytes:
    return repr((chat["chat_id"], chat["jid"], chat["chat_name"], chat["chat_type"], chat["slug"])).encode() + b"\n"
