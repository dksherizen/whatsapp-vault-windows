"""Incremental Markdown and CSV archive and standalone AI folder exports."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import ai_markdown as md
from .archive_reuse import ARCHIVE_FORMAT, ArchiveReuse, month_bounds
from .db import VaultDB, format_media_ai_text
from .media import valid_media_path
from .reader import DEFAULT_ZONE, RECENT_DAYS, zone
from .system_events import event_label, readable_type

BUNDLE_CSV_COLUMNS = [
    "timestamp_iso",
    "date",
    "time",
    "chat_id",
    "chat_name",
    "chat_type",
    "sender",
    "direction",
    "message_type",
    "text",
    "reply_to_sender",
    "reply_to_snippet",
    "reactions",
    "media_type",
    "media_rel_path",
    "media_ai_text",
    "message_id",
]

# Keep portable-v1 ZIPs compatible with existing verifiers.
MESSAGE_CSV_COLUMNS = BUNDLE_CSV_COLUMNS + ["timestamp_local", "system_event", "source", "ios_message_type"]

CHATS_INDEX_COLUMNS = [
    "chat_id",
    "chat_name",
    "chat_type",
    "message_count",
    "media_count",
    "first_message_iso",
    "last_message_iso",
    "months_csv",
    "folder_path",
]

MONTHS_INDEX_COLUMNS = [
    "month",
    "message_count",
    "chat_count",
    "media_count",
    "file_path",
]

_CSV_BUFFER_BYTES = 2 * 1024 * 1024
_SENDER = MESSAGE_CSV_COLUMNS.index("sender")
_TYPE = MESSAGE_CSV_COLUMNS.index("message_type")
_AI_TEXT = MESSAGE_CSV_COLUMNS.index("media_ai_text")
_MEDIA_PATH = MESSAGE_CSV_COLUMNS.index("media_rel_path")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class AIArchiveReport:
    target_dir: str
    months_total: int
    chats_total: int
    messages_indexed: int
    media_indexed: int
    files_written: int
    files_unchanged: int
    updated_at: float
    files_pruned: int = 0
    filtered: bool = False
    media_enriched: int = 0
    months_reused: int = 0
    messages_reused: int = 0
    reader_info: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_dir": self.target_dir,
            "months_total": self.months_total,
            "months_reused": self.months_reused,
            "messages_reused": self.messages_reused,
            "chats_total": self.chats_total,
            "messages_indexed": self.messages_indexed,
            "media_indexed": self.media_indexed,
            "media_enriched": self.media_enriched,
            "files_written": self.files_written,
            "files_unchanged": self.files_unchanged,
            "files_pruned": self.files_pruned,
            "filtered": self.filtered,
            "updated_at": self.updated_at,
        }


def make_chat_slug(title: str, jid: str) -> str:
    """Create a deterministic filesystem-safe folder slug: <safe-chat-slug>__<short-id>."""
    base = SLUG_RE.sub("-", (title or "chat").lower()).strip("-")[:42] or "chat"
    short_id = hashlib.sha256((jid or title).encode("utf-8")).hexdigest()[:8]
    return f"{base}__{short_id}"


def _atomic_write_text(path: Path, content: str | Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    out = tmp.open("xb")
    try:
        with out:
            if isinstance(content, Path):
                with content.open("rb") as source:
                    shutil.copyfileobj(source, out, length=256 * 1024)
            else:
                out.write(content.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def spreadsheet_text(value: Any) -> Any:
    """Force formula-like values to text in spreadsheets. JSON stays verbatim."""
    if not isinstance(value, str):
        return value
    if value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def _render_csv(columns: list[str], rows: list[list[Any]]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, dialect="excel")
    writer.writerow(columns)
    writer.writerows(map(spreadsheet_text, row) for row in rows)
    return buf.getvalue()


def _format_reactions(reactions_json: str) -> str:
    try:
        items = json.loads(reactions_json or "[]")
    except json.JSONDecodeError:
        return ""
    if not isinstance(items, list):
        return ""
    parts = []
    for item in items:
        if isinstance(item, dict):
            emoji = str(item.get("emoji") or "").strip()
            sender = str(item.get("sender") or "").strip()
            if emoji:
                parts.append(f"{emoji}({sender})" if sender else emoji)
        elif isinstance(item, str) and item.strip():
            parts.append(item.strip())
    return " ".join(parts)


def _ts_parts(ts: float) -> tuple[str, str, str, str, str]:
    dt = _EPOCH + timedelta(seconds=float(ts or 0.0))
    iso = dt.isoformat(timespec="seconds").replace("+00:00", "Z")
    return iso, iso[:10], iso[11:19], iso[:4], iso[:7]


@dataclass
class _Snapshot:
    """Track only originals referenced by this exact export revision."""

    include_media: bool
    filtered: bool
    originals: dict[str, tuple[str, int]] = field(default_factory=dict)


class _MessageFiles:
    """Spool every view with one shared buffer budget and one source cursor."""

    def __init__(self, scratch: Path, snapshot: _Snapshot | None, *, indexed: bool, time_zone=DEFAULT_ZONE, recent_day=None) -> None:
        self.scratch = scratch
        self.snapshot = snapshot
        self.indexed = indexed
        self.zone = zone(time_zone) if indexed else None
        self.recent_day = recent_day
        self.recent = {}
        self.columns = MESSAGE_CSV_COLUMNS if indexed else BUNDLE_CSV_COLUMNS
        self.media_month: dict[int, str] = {}
        self.media_root = ("../../../../media" if recent_day is not None else "../../../media") if snapshot is None else (
            "../../media" if snapshot.include_media else None
        )
        self.paths: dict[str, Path] = {}
        self.buffers: dict[str, bytearray] = {}
        self.pending_bytes = 0
        self.last_day: dict[int, str] = {}
        self.line = io.StringIO(newline="")
        self.writer = csv.writer(self.line)
        self.writer.writerow(self.columns)
        self.header = self.line.getvalue().encode("utf-8")

    def project(self, message, chat):
        row = message_csv_row(message, chat)
        if self.zone:
            local = (_EPOCH + timedelta(seconds=message["timestamp"])).astimezone(self.zone)
            row[_TYPE] = readable_type(message)
            row.extend([local.isoformat(timespec="seconds"), event_label(message), message.get("source", ""),
                        message.get("ios_message_type")])
        return row

    def recent_files(self, query, chats):
        """Read a bounded window from the same SQLite snapshot as the monthly pages."""
        if self.recent_day is None:
            return
        first = self.recent_day - timedelta(days=RECENT_DAYS - 1)
        for offset in range(RECENT_DAYS):
            day = (first + timedelta(days=offset)).isoformat()
            rel = f"recent/{day}.csv"
            self.recent[rel] = 0
            self._append(rel, b"", self.header)
        start = datetime.combine(first, datetime.min.time(), self.zone)
        end = start + timedelta(days=RECENT_DAYS)
        for message in query(bounds=(start.timestamp() - 0.000001, end.timestamp())):
            chat = chats[message["chat_id"]]
            row = self.project(message, chat)
            rel = f"recent/{row[len(BUNDLE_CSV_COLUMNS)][:10]}.csv"
            if rel in self.recent:
                self._csv(rel, chat, row, True)
                self.recent[rel] += 1

    def _append(self, rel: str, data: bytes, header: bytes = b"") -> None:
        if rel not in self.paths:
            self.paths[rel] = self.scratch / str(len(self.paths))
            self.buffers[rel] = bytearray(header)
            self.pending_bytes += len(header)
        if rel not in self.buffers:
            self.buffers[rel] = bytearray()
        self.buffers[rel].extend(data)
        self.pending_bytes += len(data)

    def add_media(self, chat: dict, row: list[Any], message: dict) -> None:
        page = f"Chats/{chat['slug']}/Media.md"
        entry = md.media_entry(row, message, self.media_root, indexed=self.indexed)
        month = row[0][:7]
        if self.indexed and self.media_month.get(chat["chat_id"]) != month:
            entry = f"## {month}\n\n" + entry
            self.media_month[chat["chat_id"]] = month
        header = md.media_header(chat["chat_name"]).encode() if page not in self.paths else b""
        self._append(page, entry.encode(), header)
        if self.pending_bytes >= _CSV_BUFFER_BYTES:
            self.flush()

    def add(self, month_file: str, chat: dict, row: list[Any], message: dict, *, with_media: bool = True, global_only: bool = False) -> None:
        month = row[0][:7]
        if global_only:
            self._csv(month_file, chat, row, True)
            return
        title = chat["chat_name"]
        folder = f"Chats/{chat['slug']}"
        page = f"{folder}/{month}.md"
        new_day = row[1] != self.last_day.get(chat["chat_id"])
        self.last_day[chat["chat_id"]] = row[1]
        block = md.message_block(row, message, self.media_root, new_day)
        header = md.month_header(title, month).encode() if page not in self.paths else b""
        self._append(page, block.encode(), header)
        sha = message["media_sha256"]
        if sha:
            rel = message["media_rel_path"]
            if self.snapshot and self.snapshot.include_media:
                if not valid_media_path(sha, rel):
                    raise ValueError("Attachment unavailable. Reimport it or create the folder without originals.")
                self.snapshot.originals[sha] = (rel, message["media_size_bytes"])
            if with_media:
                self.add_media(chat, row, message)
            if self.media_root is None:
                row[_MEDIA_PATH] = ""

        self._csv(month_file, chat, row, False)

    def _csv(self, month_file, chat, row, global_only):
        self.line.seek(0)
        self.line.truncate()
        self.writer.writerow(map(spreadsheet_text, row))
        data = self.line.getvalue().encode("utf-8")
        self._append(month_file, data, self.header)
        if not global_only:
            self._append(f"{chat['folder_path']}/{row[0][:7]}.csv", data, self.header)
        if self.pending_bytes >= _CSV_BUFFER_BYTES:
            self.flush()

    def flush(self) -> None:
        # Avoid keeping a descriptor (or a large buffer) per active chat.
        for rel, data in self.buffers.items():
            with self.paths[rel].open("ab") as stream:
                stream.write(data)
        self.buffers.clear()
        self.pending_bytes = 0


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(256 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def archive_chat_slugs(chats: list[dict[str, Any]]) -> dict[int, str]:
    """Keep existing short paths unless two chats would share one directory."""
    slugs = {c["id"]: make_chat_slug(c["title"], c["jid"]) for c in chats}
    counts = Counter(slugs.values())
    for ch in chats:
        cid = ch["id"]
        if counts[slugs[cid]] > 1:
            slugs[cid] += hashlib.sha256(ch["jid"].encode("utf-8")).hexdigest()[8:16]
    if len(set(slugs.values())) != len(slugs):
        raise ValueError("Cannot assign unique CSV folders to every chat.")
    return slugs


def message_csv_row(m: dict[str, Any], ch: dict[str, Any]) -> list[Any]:
    """Project one snapshot row before spreadsheet escaping."""
    iso, date_s, time_s, _, _ = _ts_parts(m["timestamp"])
    reply_sender = m["reply_sender"] or ""
    if not reply_sender and m["reply_from_me"] is not None:
        reply_sender = "You" if m["reply_from_me"] else ch["title"]
    return [
        iso, date_s, time_s, ch["id"], ch["title"], "group" if ch["is_group"] else "direct",
        m.get("sender_name") or ("You" if m.get("from_me") else ch["title"]),
        "outgoing" if m.get("from_me") else "incoming",
        m.get("message_type") or "text",
        m.get("body") or m.get("media_caption") or "",
        reply_sender,
        (m.get("reply_preview") or "").replace("\r", " ").replace("\n", " ")[:140],
        _format_reactions(m.get("reactions_json") or "[]"),
        (m.get("media_mime_type") or "") if m.get("media_sha256") else "",
        f"media/{m['media_rel_path']}" if valid_media_path(m.get("media_sha256"), m.get("media_rel_path")) else "",
        format_media_ai_text(m) if m.get("media_sha256") else "",
        str(m.get("external_id") or f"msg_{m['id']}"),
    ]


def _collect_rows(
    db: VaultDB, allowed: Optional[Iterable[int]], files: _MessageFiles, reuse: ArchiveReuse | None,
    progress: Callable[[str], None] | None = None,
):
    """Read one committed revision and release it before publishing to a slow share."""
    versions = {}
    plan = reuse or ArchiveReuse("", {}, allowed is not None)
    with db.archive_queries(allowed, revisions=versions) as (chats, query):
        slugs = archive_chat_slugs(chats)
        stats = {}
        for chat in chats:
            cid = chat["id"]
            stats[cid] = {
                "chat_id": cid, "jid": chat["jid"], "chat_name": chat["title"],
                "chat_type": "group" if chat["is_group"] else "direct",
                "slug": slugs[cid], "folder_path": f"by-chat/{slugs[cid]}",
                "message_count": 0, "media_count": 0, "first_iso": "", "last_iso": "",
                "months": set(), "media_months": {}, "participants": set(),
            }
        by_id = {chat["id"]: chat for chat in chats}
        additions = plan.prepare(stats, versions)
        for cid in additions or ():
            # A newly allowed conversation may have messages from before the
            # change tracker was installed. Only inspect this chat's time index.
            for stamp in query.chat_times(int(cid)):
                plan.dirty.setdefault(_ts_parts(stamp)[4], set()).add(cid)
        changed = plan.changed()
        targets = [None] if changed is None else changed
        for number, target in enumerate(targets, 1):
            if progress and target:
                progress(f"Updating {target} ({number:,} of {len(targets):,} changed months)…")
            rows = query(bounds=month_bounds(target)) if target else query()
            with closing(rows):
                for count, message in enumerate(rows, 1):
                    if progress and count % 5000 == 0:
                        progress(f"Indexing archive messages: {count:,} read…")
                    cid = message["chat_id"]
                    row = files.project(message, by_id[cid])
                    month = row[0][:7]
                    if target and month != target:
                        continue
                    plan.observe(month, row, message)
                    files.add(f"by-month/{month[:4]}/{month}.csv", stats[cid], row, message,
                              with_media=changed is None,
                              global_only=bool(target and str(cid) not in plan.dirty[month]))
        results, media_chats = plan.summarize(stats)
        if media_chats:
            if progress:
                progress(f"Updating {len(media_chats):,} changed attachment lists…")
            for message in query(media_chats=media_chats):
                cid = message["chat_id"]
                files.add_media(stats[cid], files.project(message, by_id[cid]), message)
        files.recent_files(query, by_id)
    files.flush()
    return results


def _stamp(info):
    return [info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _stale_files(root: Path, expected: dict[str, str], inventory=None, *, root_only=False) -> tuple[list[Path], list[Path]]:
    """Identify only generated names and abandoned atomic-write files."""
    stale = []
    folders = []

    def leftover(path: Path) -> str:
        match = re.fullmatch(r"\.(.+)\.[a-f0-9]{8}\.tmp", path.name)
        return match[1] if match else ""

    def check_temp(path: Path) -> None:
        # A different PC could still be writing its own replacement.
        if path.is_symlink() or time.time() - path.stat().st_mtime < 60:
            raise RuntimeError("Another archive update may be active. Retry in a minute.")
        stale.append(path)

    # For an inventory pass we do not yet know which root names are generated.
    for parent in (() if inventory is not None else (root, root / "AI-SKILLS")):
        if parent.resolve() != parent:
            raise ValueError("Archive directory redirects elsewhere.")
        if parent.is_dir():
            for path in parent.iterdir():
                name = leftover(path)
                if name and path.is_file() and (
                    (parent / name).relative_to(root).as_posix() in expected
                    or (parent == root and name == ".ai-archive-state.json")
                ):
                    check_temp(path)

    if root_only:
        return stale, folders
    for section in ("by-chat", "by-month", "Chats"):
        parent = root / section
        if parent.resolve() != parent:
            raise ValueError(f"Archive directory redirects elsewhere: {section}")
        if not parent.is_dir():
            continue
        with os.scandir(parent) as entries:
            children = list(entries)
        for child in children:
            folder = Path(child.path)
            if not child.is_dir():
                continue
            if section in ("by-chat", "Chats"):
                if not re.fullmatch(r"[a-z0-9-]+__(?:[a-f0-9]{8}){1,2}", folder.name):
                    continue
            elif not re.fullmatch(r"(?:[0-9]{4}|[0-9]{3}-|[0-9]{2}-[01]|[0-9]-[01][0-9])", folder.name):
                continue
            if child.is_symlink() or getattr(child.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                raise ValueError("Archive folder redirects elsewhere.")
            folders.append(folder)
            with os.scandir(folder) as entries:
                pages = list(entries)
            for page in pages:
                path = Path(page.path)
                tmp_name = leftover(path)
                name = tmp_name or path.name
                # Older Unix builds used 1–3 digits for years before 1000.
                if section == "Chats":
                    if not re.fullmatch(r"(?:INDEX|Media|[0-9]{4}-(?:0[1-9]|1[0-2]))\.md", name):
                        continue
                elif not re.fullmatch(r"[0-9]{1,4}-(?:0[1-9]|1[0-2])\.csv", name):
                    continue
                if section == "by-month" and folder.name != name[:4]:
                    continue
                if tmp_name:
                    check_temp(path)
                else:
                    rel = f"{section}/{folder.name}/{name}"
                    if inventory is not None and page.is_file(follow_symlinks=False):
                        info = page.stat(follow_symlinks=False)
                        if not getattr(info, "st_file_attributes", 0) & 0x400:
                            inventory[rel] = _stamp(info)
                    if rel not in expected:
                        stale.append(path)
    return stale, folders


def build_ai_archive(
    db: VaultDB,
    target_dir: Path,
    *,
    full_rebuild: bool = False,
    portable: bool = False,
    allowed_chat_ids: Optional[Iterable[int]] = None,
    progress: Callable[[str], None] | None = None,
    file_progress: Callable[[int, int], None] | None = None,
    automatic: bool = False, recent_day=None,
) -> AIArchiveReport:
    """Build or incrementally refresh the Markdown and CSV archive at target_dir.

    When allowed_chat_ids is provided, ONLY those chats are indexed and any stale
    generated per-chat or monthly files belonging to unselected chats are pruned.
    """
    target = Path(target_dir).expanduser()
    root = target.parent.resolve() / target.name
    _check_target(root)
    # In 2.0 the automatic local AI view obeys the very same selection as exports.
    if not portable and allowed_chat_ids is None and root == db.db_path.parent / "ai-archive":
        allowed_chat_ids = db.get_effective_sync_chat_ids()
    with tempfile.TemporaryDirectory(prefix="wavault-csv-") as tmp:
        report = _build_archive(
            db, root, Path(tmp),
            full_rebuild, portable, allowed_chat_ids, progress=progress, file_progress=file_progress, automatic=automatic, recent_day=recent_day,
        )
    return report


def _check_target(path: Path) -> None:
    if path.resolve() != path:
        raise ValueError("Archive path redirects outside its expected location.")


def _verified_page(path: Path, expected: str) -> bool:
    _check_target(path)
    return path.is_file() and _file_digest(path) == expected


def _build_archive(
    db: VaultDB, root: Path, scratch: Path, full_rebuild: bool, portable: bool,
    allowed_chat_ids: Optional[Iterable[int]], snapshot: _Snapshot | None = None,
    progress: Callable[[str], None] | None = None,
    file_progress: Callable[[int, int], None] | None = None,
    automatic: bool = False, recent_day=None,
) -> AIArchiveReport:
    _check_target(root / ".ai-archive-state.json")
    root.mkdir(parents=True, exist_ok=True)
    state_file = root / ".ai-archive-state.json"

    previous = {}
    if not full_rebuild and state_file.is_file():
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("complete") is not False
                    and isinstance(data.get("file_hashes"), dict)):
                previous = data
        except (OSError, ValueError, RecursionError):
            pass
    prev_hashes = previous.get("file_hashes", {})
    is_filtered = snapshot.filtered if snapshot else allowed_chat_ids is not None
    new_hashes: dict[str, str] = {}
    files_written: dict[Path, str | Path] = {}

    # Only reuse stamps for this PC's own pages. The shared manifest alone
    # cannot authorize a skip. ArchiveReuse checks our private receipt first.
    local = root == db.db_path.parent / "ai-archive" and snapshot is None and not portable and not is_filtered
    paired = recent_day is not None and snapshot is None and not portable
    inventory = {}
    if local or paired:
        candidates, scanned_folders = _stale_files(root, {}, inventory)
    # Bind stamps to a destination and day, so a move, manual check or day
    # rollover verifies all page bytes even if timestamps were preserved.
    time_zone = db.get_setting("archive_time_zone") or DEFAULT_ZONE
    stamp_scope = [str(root), db.get_setting("sync_v2_id"), recent_day.isoformat(), time_zone] if paired else None

    def verified(rel, digest):
        stamp = inventory.get(rel)
        if automatic and stamp and reuse and reuse.old_stamps.get(rel) == stamp:
            if local or (paired and reuse.old.get("stamp_scope") == stamp_scope):
                return True
        return _verified_page(root / rel, digest)

    def write_if_changed(rel_path: str, content: str | Path) -> None:
        digest = _file_digest(content) if isinstance(content, Path) else hashlib.sha256(content.encode()).hexdigest()
        new_hashes[rel_path] = digest
        full_path = root / rel_path
        # A sync client may deliver the state file before the CSV it describes.
        if prev_hashes.get(rel_path) == digest and verified(rel_path, digest):
            return
        _check_target(full_path)
        files_written[full_path] = content

    # Summaries live only in the private vault. Local and shared targets have independent checkpoints.
    key = "archive_receipts." + ("local" if root == db.db_path.parent / "ai-archive" else "mirror")
    reuse = None
    saved = ""
    if not portable and snapshot is None:
        saved = db.get_setting(key)
        cache = db.get_setting(key + ".delta")
        reuse = ArchiveReuse(saved, prev_hashes, is_filtered, cache, time_zone)
    # An iterator must survive a repair pass without silently becoming empty.
    if allowed_chat_ids is not None:
        allowed_chat_ids = tuple(allowed_chat_ids)
    # Full ZIP bundles keep the original, strictly verified Markdown layout.
    # Live, shared and standalone assistant folders use the new media catalog.
    indexed = not portable or snapshot is not None
    files = _MessageFiles(scratch, snapshot, indexed=indexed, time_zone=time_zone, recent_day=recent_day)
    rows = _collect_rows(db, allowed_chat_ids, files, reuse, progress)
    if progress:
        progress("Verifying previously saved AI archive pages…")
    # Release the database snapshot before checking a potentially slow drive.
    # On damage, retry once with a fresh snapshot and no unverified inputs.
    if reuse and not all(verified(path, digest) for path, digest in reuse.reused.items()):
        for path in files.paths.values():
            path.unlink(missing_ok=True)
        files = _MessageFiles(scratch, snapshot, indexed=indexed, time_zone=time_zone, recent_day=recent_day)
        reuse = ArchiveReuse("", {}, is_filtered, time_zone=time_zone)
        rows = _collect_rows(db, allowed_chat_ids, files, reuse, progress)
    if reuse:
        new_hashes.update(reuse.reused)
    (months_manifest, chat_stats, enriched_shas_by_kind, total_media_enriched_refs,
     first_global_iso, last_global_iso) = rows
    if progress:
        progress("Preparing updated transcripts and chat indexes…")
    for rel, path in files.paths.items():
        write_if_changed(rel, path)
    messages_indexed = sum(m["message_count"] for m in months_manifest)
    total_media_refs = sum(st["media_count"] for st in chat_stats.values())
    if indexed:
        for month in months_manifest:
            month.update(row_count=month["message_count"], sha256=new_hashes[month["file_path"]])
    months_index_rows = [[entry[key] for key in MONTHS_INDEX_COLUMNS] for entry in months_manifest]
    months_sorted = [entry["month"] for entry in months_manifest]
    chats_index_rows: list[list[Any]] = []
    chats_manifest: list[dict[str, Any]] = []

    for st in sorted(chat_stats.values(), key=lambda s: (-s["message_count"], s["chat_name"].lower())):
        cid = st["chat_id"]
        c_months = sorted(st["months"])
        monthly_paths: list[str] = []
        for month_s in c_months:
            rel = f"by-chat/{st['slug']}/{month_s}.csv"
            monthly_paths.append(rel)

        folder = f"Chats/{st['slug']}"
        write_if_changed(f"{folder}/INDEX.md", md.chat_index(
            st["chat_name"], c_months, st["media_count"], st["media_months"] if indexed else None,
        ))
        chats_index_rows.append([
            cid,
            st["chat_name"],
            st["chat_type"],
            st["message_count"],
            st["media_count"],
            st["first_iso"],
            st["last_iso"],
            ";".join(c_months),
            st["folder_path"],
        ])
        chats_manifest.append({
            "chat_id": cid,
            "jid": st["jid"],
            "chat_name": st["chat_name"],
            "chat_type": st["chat_type"],
            "slug": st["slug"],
            "folder_path": st["folder_path"],
            "participants": sorted(st["participants"]),
            "message_count": st["message_count"],
            "media_count": st["media_count"],
            "first_message_iso": st["first_iso"],
            "last_message_iso": st["last_iso"],
            "months": c_months,
            "monthly_files": monthly_paths,
            "markdown_index": f"{folder}/INDEX.md",
            "markdown_files": [f"{folder}/{month}.md" for month in c_months],
            "media_index": f"{folder}/Media.md" if st["media_count"] else "",
        })
        if indexed:
            chats_manifest[-1]["media_months"] = st["media_months"]
            if reuse:
                chats_manifest[-1]["monthly_checksums"] = [
                    dict(file_path=rel, row_count=reuse.data["months"][month][str(cid)]["count"],
                         sha256=new_hashes[rel]) for month, rel in zip(c_months, monthly_paths)
                ]

    # 3. Write chats_index.csv and months_index.csv
    write_if_changed("chats_index.csv", _render_csv(CHATS_INDEX_COLUMNS, chats_index_rows))
    write_if_changed("months_index.csv", _render_csv(MONTHS_INDEX_COLUMNS, months_index_rows))

    # Preserve a user's own instructions on upgrade. Snapshots and ZIPs
    # always start empty and receive only Vault's static instructions.
    guides = {"CLAUDE.md": (md.CLAUDE_GUIDE if indexed else md.LEGACY_CLAUDE_GUIDE, md.LEGACY_CLAUDE_GUIDE)}
    if indexed:
        guides["AGENTS.md"] = (md.AGENTS_GUIDE, md.LEGACY_AGENTS_GUIDE)
    for name, (text, old) in guides.items():
        guide = root / name
        _check_target(guide)
        # Compare actual bytes, never a previous manifest from the shared folder.
        if not guide.exists() or _file_digest(guide) in {
            hashlib.sha256(version.encode()).hexdigest() for version in (text, old, old.replace("\n", "\r\n"))
        }:
            write_if_changed(name, text)

    # 4. Write index.json
    # Repeated refreshes should not churn cloud indexes just because a
    # different second elapsed. Preserve the timestamp of the last content change.
    updated_at = time.time()
    old_time = previous.get("updated_at")
    if (not files_written and previous.get("filtered") == is_filtered
            and isinstance(old_time, (int, float)) and 0 < old_time <= updated_at):
        updated_at = old_time
    updated_iso = datetime.fromtimestamp(updated_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_doc = {
        "schema_version": 1,
        "markdown_version": 1,
        "media_location": ("../../media" if recent_day is not None else "../media") if snapshot is None else (
            "media" if snapshot.include_media else None),
        "generated_by": "WhatsApp Vault",
        "updated_at": updated_iso,
        "sync_scope": "selected" if is_filtered else "all",
        "totals": {
            "chats": len(chat_stats),
            "messages": messages_indexed,
            "media_references": total_media_refs,
            "media_enriched": total_media_enriched_refs,
            "media_enrichments_by_kind": {
                "voice": len(enriched_shas_by_kind["voice"]),
                "image": len(enriched_shas_by_kind["image"]),
                "document": len(enriched_shas_by_kind["document"]),
            },
            "months": len(months_sorted),
        },
        "date_span": {
            "first_message_iso": first_global_iso,
            "last_message_iso": last_global_iso,
        },
        "columns": files.columns,
        "months": months_manifest,
        "chats": chats_manifest,
    }
    if indexed:
        index_doc["time_zone"] = time_zone
    if recent_day is not None:
        index_doc["recent"] = [dict(file_path=rel, row_count=count, sha256=new_hashes[rel])
                               for rel, count in files.recent.items()]
    if "AGENTS.md" in new_hashes:
        index_doc["attachment_guide"] = "AGENTS.md"
    write_if_changed("index.json", json.dumps(index_doc, ensure_ascii=False, indent=2) + "\n")

    write_if_changed("INDEX.md", md.archive_index(index_doc, live=not portable and snapshot is None))

    from .ai_skills import render_archive_skill_files

    # Shared copies must work on other PCs and must not contain the producer's
    # home directory or the temporary location of a ZIP snapshot.
    skill_path = "." if (
        portable or is_filtered or root != db.db_path.parent / "ai-archive"
    ) else root
    for skill_rel, skill_content in render_archive_skill_files(skill_path).items():
        write_if_changed(skill_rel, skill_content)

    # Publish data before indexes and mark an interrupted multi-file update
    # explicitly. A later refresh must not trust a partially applied manifest.
    if local or paired:
        stale = [p for p in candidates if p.relative_to(root).as_posix() not in new_hashes]
        stale.extend(_stale_files(root, new_hashes, root_only=True)[0])
        folders = scanned_folders
    else:
        stale, folders = _stale_files(root, new_hashes)
    if recent_day is not None:
        recent_dir = root / "recent"
        _check_target(recent_dir)
        if recent_dir.is_dir():
            for page in recent_dir.iterdir():
                # Only the reserved daily filenames can expire from this generated view.
                rel = "recent/" + page.name
                if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.csv", page.name) and rel not in new_hashes:
                    _check_target(page)
                    if page.is_file():
                        stale.append(page)
    if files_written or stale:
        _atomic_write_text(state_file, '{"complete":false}\n')
        total = len(files_written)
        if total and file_progress:
            file_progress(0, total)
        for number, (path, content) in enumerate(files_written.items(), 1):
            _atomic_write_text(path, content)
            if file_progress:
                file_progress(number, total)
            elif progress and (number == 1 or number % 100 == 0 or number == total):
                progress(f"Saving AI archive files: {number:,} of {total:,}…")
            if (local or paired) and path.parent.parent != root and path.parent != root:
                inventory[path.relative_to(root).as_posix()] = _stamp(path.stat())
        for path in stale:
            path.unlink(missing_ok=True)
        pruned = {p.parent for p in stale}
        for folder in folders:
            if folder in pruned and not any(folder.iterdir()):
                folder.rmdir()
        previous = {}  # Replace the incomplete marker even for a repair with identical hashes.

    # Persist incremental state
    state_payload = {
        "updated_at": updated_at,
        "filtered": is_filtered,
        "months_total": len(months_sorted),
        "chats_total": len(chat_stats),
        "messages_indexed": messages_indexed,
        "media_indexed": total_media_refs,
        "file_hashes": new_hashes,
    }
    if state_payload != previous:
        _atomic_write_text(state_file, json.dumps(state_payload, indent=2) + "\n")

    if snapshot is None:
        settings = {"last_ai_archive_ts": str(updated_at)}
        if reuse:
            if paired:
                reuse.data["stamp_scope"] = stamp_scope
            reuse.stamps = {rel: inventory[rel] for rel in new_hashes if rel in inventory}
            receipts = reuse.receipts(new_hashes)
            delta = reuse.cache()
            if receipts != saved:
                settings[key] = receipts
            if delta != cache:
                settings[key + ".delta"] = delta
        db.set_settings(settings)

    info = {}
    if recent_day is not None:
        info = dict(pc_id=root.name, archive_format=ARCHIVE_FORMAT, local_day=recent_day.isoformat(), time_zone=time_zone,
                    index_sha256=new_hashes["index.json"], sync_scope=index_doc["sync_scope"],
                    total_chats=len(chat_stats), total_messages=messages_indexed,
                    newest_message_at=last_global_iso or None, recent=index_doc["recent"])
    return AIArchiveReport(
        target_dir=str(root), reader_info=info,
        months_total=len(months_sorted),
        months_reused=reuse.months_reused if reuse else 0,
        messages_reused=reuse.messages_reused if reuse else 0,
        chats_total=len(chat_stats),
        messages_indexed=messages_indexed,
        media_indexed=total_media_refs,
        files_written=len(files_written),
        files_unchanged=len(new_hashes) - len(files_written),
        files_pruned=len(stale),
        filtered=is_filtered,
        media_enriched=total_media_enriched_refs,
        updated_at=updated_at,
    )


def _copy_originals(db: VaultDB, root: Path, snapshot: _Snapshot) -> int:
    """Verify exactly the bytes copied into the private, unpublished folder."""
    total = sum(size for _, size in snapshot.originals.values())
    if total > shutil.disk_usage(root).free:
        raise ValueError(
            f"Original attachments need {total:,} additional bytes. Free space or omit originals."
        )
    for sha, (rel, size) in snapshot.originals.items():
        source = db.media_store.root / rel
        target = root / "media" / rel
        error = (
            f"Attachment {sha[:12]} is missing or damaged. Run Integrity Check and "
            "reimport the original or create the folder without original attachments."
        )
        if source.resolve() != source or not source.is_file() or source.stat().st_size != size:
            raise ValueError(error)
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with source.open("rb") as reader, target.open("xb") as writer:
            while chunk := reader.read(256 * 1024):
                digest.update(chunk)
                writer.write(chunk)
        if digest.hexdigest() != sha or target.stat().st_size != size:
            raise ValueError(error)
    return total


def create_ai_folder(
    db: VaultDB, *, include_media: bool = False, expected_chat_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Make a separate, movable folder. Never copy the live mirror, DB, or settings."""
    scope = db.get_sync_filter()
    ids = scope["effective_chat_ids"]
    if scope["needs_review"] or not ids:
        raise ValueError("Save a privacy selection with at least one chat before creating a folder.")
    stale = "Privacy settings changed. Reload and review the saved selection before trying again."
    if expected_chat_ids is not None and ids != expected_chat_ids:
        raise RuntimeError(stale)
    snapshot = _Snapshot(include_media, scope["mode"] == "selected")
    parent = db.db_path.parent / "AI Folders"
    _check_target(parent)
    shared = db.get_setting("sync_folder", "").strip()
    if shared:
        # Never write private snapshots into a previously configured sync tree.
        # Avoid opening the network drive just to create an offline copy.
        shared_root = Path(os.path.abspath(shared))
        if parent.is_relative_to(shared_root) or shared_root.is_relative_to(parent):
            raise ValueError("Choose a shared folder outside the private AI Folders directory.")
    parent.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    destination = parent / f"Vault-{stamp}-{uuid.uuid4().hex[:8]}"
    # A single rename on the same volume publishes the complete copy. On error
    # discard even a partially copied attachment and leave earlier exports intact.
    with tempfile.TemporaryDirectory(dir=parent, prefix=".building-") as work:
        root = Path(work) / "folder"
        with tempfile.TemporaryDirectory(prefix="wavault-pages-") as scratch:
            report = _build_archive(db, root, Path(scratch), True, True, ids, snapshot)
        (root / ".ai-archive-state.json").unlink()
        (root / "ChatGPT.md").write_text(md.CHATGPT_GUIDE, encoding="utf-8")
        media_bytes = _copy_originals(db, root, snapshot)
        if report.chats_total != len(ids) or scope != db.get_sync_filter():
            raise RuntimeError(stale)
        # On Windows, a scanner or sync client may briefly hold an opened
        # directory. Retry only a sharing error and never replace a destination.
        for delay in (0, .03, .1, .2, .4):
            if delay:
                time.sleep(delay)
            _check_target(parent)
            if scope != db.get_sync_filter():
                raise RuntimeError(stale)
            try:
                root.rename(destination)
                break
            except PermissionError:
                if delay == .4:
                    raise
    return {
        "target_dir": str(destination),
        "chats_total": report.chats_total,
        "messages_indexed": report.messages_indexed,
        "media_files": len(snapshot.originals),
        "media_bytes": media_bytes,
        "filtered": report.filtered,
    }


def get_ai_archive_status(db: VaultDB, local_target: Path) -> dict[str, Any]:
    enabled = db.get_setting("ai_archive_enabled", "1") != "0"
    last_ts = None
    sync_folder = db.get_setting("sync_folder", "").strip()
    if db.get_setting("sync_v2_id"):
        sync_folder = ""
    active_dir = (Path(sync_folder) / "ai-archive") if sync_folder else local_target
    state_file = active_dir / ".ai-archive-state.json"
    months_total = 0
    chats_total = 0
    messages_indexed = 0
    media_indexed = None
    # An offline or access-restricted share must not obscure local settings.
    index_exists = False
    interrupted = False
    try:
        index_exists = (active_dir / "INDEX.md").is_file()
        st = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else None
        if isinstance(st, dict):
            interrupted = st.get("complete") is False
            if index_exists and not interrupted:
                last_ts = float(st.get("updated_at") or 0) or None
            months_total, chats_total, messages_indexed = (
                int(st.get(k) or 0) for k in ("months_total", "chats_total", "messages_indexed")
            )
            if "media_indexed" in st:
                media_indexed = int(st["media_indexed"])
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    return {
        "enabled": enabled,
        "target_dir": str(active_dir),
        "mirrored_to_sync_folder": bool(sync_folder),
        "months_indexed": months_total,
        "chats_indexed": chats_total,
        "messages_indexed": messages_indexed,
        "media_indexed": media_indexed,
        "last_updated_ts": last_ts,
        "index_exists": index_exists and not interrupted,
        "refresh_interrupted": interrupted,
    }
