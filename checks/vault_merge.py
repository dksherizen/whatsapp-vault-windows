"""Rehearse a union in private storage. Never modify or repoint a source."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import time
import uuid

from whatsapp_vault import cloud_sync as sync
from whatsapp_vault.ai_archive import _file_digest as _digest
from whatsapp_vault.db import VaultDB, normalize_jid

RESERVE = 5 * 2**30


def _overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def _plain(path):
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_reparse_tag", 0) & 0x20000000
        or path.resolve(strict=True) != path
        or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
    ):
        raise ValueError("Merge stopped at a link, redirect or special file.")
    return info


def _folder(db, value, *, allow_drive=False):
    path = Path(value)
    if not path.is_absolute() or (path == path.parent and not allow_drive) or not path.is_dir():
        raise ValueError("Choose an existing dedicated folder.")
    _plain(path)
    if any((ancestor / ".vault-private-recovery").exists() for ancestor in (path, *path.parents)):
        raise ValueError("Keep recovery copies private. Choose a folder outside previous trials.")
    if _overlap(path, db.db_path.parent):
        raise ValueError("Keep merge folders separate from the local Vault profile.")
    sync._check_location(db, path)
    return path


def discover(db):
    """Bounded lookup beside the current pairing and in Google Drive's My Drive."""
    paired = db.get_setting("sync_folder")
    candidates = set()
    parents = set()
    if paired:
        current = Path(paired)
        candidates.add(current)
        parents.add(current.parent)
        parents.update(p for p in current.parents if p.name.casefold() == "my drive")
    if os.name == "nt":
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        parents.update(Path(f"{chr(65 + i)}:/My Drive") for i in range(2, 26) if mask & (1 << i))
    for parent in parents:
        for suffix in ("Whatsapp_Vault", "Whatsapp Backup/Vault Sync"):
            candidates.add(parent / suffix)
    found = []
    for path in sorted(candidates):
        try:
            sync.read_identity(_folder(db, path))
            found.append(str(path))
        except (OSError, ValueError):
            continue
    return found


def _bundles(root):
    directory = root / "bundles"
    _plain(directory)
    items = sorted(directory.iterdir())
    if not items:
        raise ValueError("A source has no bundles. Wait for Drive to finish.")
    for path in items:
        if not sync.BUNDLE_FILENAME_RE.fullmatch(path.name) or not stat.S_ISREG(_plain(path).st_mode):
            raise ValueError("Unexpected or unfinished bundle. Wait for the folder to settle.")
        yield path


def _signature(roots):
    return tuple(
        (sync.read_identity(root), tuple((p.name, _digest(p)) for p in _bundles(root))) for root in roots
    )


@dataclass
class Review:
    roots: tuple
    signature: tuple
    keys: dict
    originals: dict
    summary: str
    blocked: bool


def preview(db, left, right, progress):
    roots = tuple(_folder(db, path) for path in (left, right))
    if any(not (root / sync.MARKER).is_file() for root in roots):
        raise ValueError("Choose the two Vault roots containing Vault2-beta.id.")
    if _overlap(*roots):
        raise ValueError("Choose two separate Vault folders.")
    signature = _signature(roots)
    if signature[0][0] == signature[1][0]:
        raise ValueError("These folders have the same Vault ID. Do not merge them.")
    seen, originals, names = {}, {}, {}
    conflicts, times, replies, links = set(), set(), set(), set()
    missing_ids = 0
    for side, (root, (_, files)) in enumerate(zip(roots, signature)):
        for n, (name, digest) in enumerate(files, 1):
            progress(f"Comparing source {side + 1} · bundle {n} of {len(files)}")
            if names.setdefault(name.casefold(), (name, digest)) != (name, digest):
                raise ValueError("Bundle names collide with different content. Review separately.")
            doc = sync._read_bundle(root / "bundles" / name, name[:-8])
            for media in doc["media"]:
                originals[media["rel_path"]] = media["sha256"]
            for row in doc["messages"]:
                ext = (row.get("external_id") or "").strip()
                if not ext:
                    missing_ids += 1
                    continue
                key = (normalize_jid(row["chat_jid"]), ext)
                sha = row.get("media_sha256") or ""
                fields = (
                    row.get("body") or "",
                    row.get("message_type") or "text",
                    bool(row.get("from_me")),
                    row.get("media_caption") or "",
                )
                content = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).digest()
                timestamp = float(row["timestamp"])
                reply = row.get("reply_to_external_id") or ""
                if key in seen:
                    flags, old, previous, when, ref = seen[key]
                    if content != previous or (old and sha and old != sha):
                        conflicts.add(key)
                    if timestamp != when:
                        times.add(key)
                    if reply != ref:
                        replies.add(key)
                    if bool(old) != bool(sha):
                        links.add(key)
                    seen[key] = (flags | (1 << side), old or sha, previous, when, ref)
                else:
                    seen[key] = (1 << side, sha, content, timestamp, reply)
            del doc
    if _signature(roots) != signature:
        raise ValueError("The source bundles changed. Preview again.")
    counts = [sum(v[0] == i for v in seen.values()) for i in (1, 2, 3)]
    with db._archive_reader(None) as conn:
        local_only = sum(
            (jid, ext) not in seen
            for jid, ext in conn.execute(
                "SELECT c.jid, m.external_id FROM messages m JOIN chats c ON c.id=m.chat_id"
            )
        )
    summary = (
        f"First only {counts[0]:,}   ·   Second only {counts[1]:,}   ·   Shared {counts[2]:,}\n"
        f"{len(seen):,} distinct message keys   ·   {len(set(originals.values())):,} media hashes (unverified)\n"
        f"{len(links):,} differing media links   ·   {len(times):,} timestamp differences   ·   "
        f"{len(replies):,} reply differences\n"
        f"{len(conflicts):,} conflicting content or attachments   ·   {missing_ids:,} rows without IDs\n"
        f"{local_only:,} local rows outside this union. Only shared bundles are combined."
    )
    blocked = bool(conflicts or missing_ids or not seen)
    if blocked:
        summary += "\nAutomatic merge blocked. Keep both originals for individual review."
    elif times or replies:
        summary += "\nOriginal bundles retain both versions. Displayed times and replies may depend on import order."
    return Review(roots, signature, {k: v[1] for k, v in seen.items()}, originals, summary, blocked)


def _inventory(root):
    _plain(root)
    stack = [root]
    result = {}
    while stack:
        for path in stack.pop().iterdir():
            info = _plain(path)
            if stat.S_ISDIR(info.st_mode):
                stack.append(path)
            else:
                result[path.relative_to(root)] = (info.st_size, info.st_mtime_ns)
    return result


def _copy(source, target, expected=None):
    _plain(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    _plain(target.parent)
    digest = hashlib.sha256()
    with source.open("rb") as src, target.open("xb") as dst:
        while chunk := src.read(1024 * 1024):
            digest.update(chunk)
            dst.write(chunk)
    value = digest.hexdigest()
    if (expected and expected != value) or _digest(target) != value:
        raise ValueError("Copy verification failed. Keep the original folders and check disk health.")
    return value


def _private(db, plan, parent, *, allow_drive=False):
    parent = _folder(db, parent, allow_drive=allow_drive)
    protected = list(plan.roots) if plan else []
    if db.get_setting("sync_folder"):
        protected.append(Path(db.get_setting("sync_folder")).resolve())
    for env in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial", "Dropbox"):
        if os.getenv(env):
            protected.append(Path(os.environ[env]).resolve())
    if os.name == "nt":
        import ctypes

        if ctypes.windll.kernel32.GetDriveTypeW(str(parent.anchor)) not in (2, 3):
            raise ValueError("Use an offline local or external disk for recovery.")
    if (
        any(_overlap(parent, root) for root in protected)
        or any(p.casefold() in ("my drive", "shared drives", "dropbox", "onedrive") for p in parent.parts)
        or any((p / sync.MARKER).exists() for p in (parent, *parent.parents))
    ):
        raise ValueError("Choose private storage outside cloud folders and Vault locations.")
    return parent


def _fresh(plan):
    if _signature(plan.roots) != plan.signature:
        raise ValueError("Vault IDs or bundles changed since preview. Start a new comparison.")


def _check_db(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        if (
            conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or conn.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Recovery database failed its integrity check.")


def _snapshot(db, plan, parent, progress):
    progress("Checking recovery space and file inventories")
    sources = {"First": plan.roots[0], "Second": plan.roots[1]} if plan else {}
    for name in ("media", "usb_staging"):
        path = (db.external.root() if getattr(db, "external", None) else db.db_path.parent) / name
        if path.exists():
            sources["Local/" + name] = path
    inventories = {key: _inventory(path) for key, path in sources.items()}
    total = sum(size for items in inventories.values() for size, _ in items.values())
    shared = sum(size for key in ("First", "Second") for size, _ in inventories.get(key, {}).values())
    needed = total + 3 * shared + 3 * db.db_path.stat().st_size + RESERVE
    if shutil.disk_usage(parent).free < needed:
        raise ValueError(
            f"Allow about {needed / 2**30:,.1f} GiB free for private copies, trial and reserve."
        )
    job = parent / ("Vault recovery " + uuid.uuid4().hex[:12])
    job.mkdir(mode=0o700)
    (job / ".vault-private-recovery").touch(exist_ok=False)
    saved = job / "Local" / "vault.db"
    db.backup_to_file(saved)
    # Recovery is self-contained. Never route a restored copy back to a live drive.
    if getattr(db, "external", None) and db.external.binding:
        from whatsapp_vault.external_storage import SETTING
        with closing(sqlite3.connect(saved)) as copy:
            copy.execute("DELETE FROM settings WHERE key=?", (SETTING,))
            copy.commit()
    _check_db(saved)
    manifest = {"Local/vault.db": _digest(saved)}
    done = 0
    for label, root in sources.items():
        for path, (size, _) in inventories[label].items():
            if len(manifest) % 100 == 1 or size > 64 * 1024**2:
                progress(f"Verifying recovery files · {done / 2**30:,.2f} of {total / 2**30:,.2f} GiB")
            dest = job / label / path
            manifest[dest.relative_to(job).as_posix()] = _copy(root / path, dest)
            done += size
        if _inventory(root) != inventories[label]:
            raise ValueError("Files changed during recovery. Leave the incomplete copy unused and retry.")
    with closing(sqlite3.connect(saved.as_uri() + "?mode=ro", uri=True)) as copy:
        for sha, relative in copy.execute("SELECT sha256, rel_path FROM media"):
            sync._check_media_reference(sha, relative)
            if manifest.get("Local/media/" + relative) != sha:
                raise ValueError(
                    "This PC has a missing or damaged local original. Keep the sources and check the local vault."
                )
    if plan:
        if _signature((job / "First", job / "Second")) != plan.signature:
            raise ValueError("Recovery bundle verification failed.")
        _fresh(plan)
    (job / "recovery-sha256.json").write_text(json.dumps(manifest), encoding="utf8")
    return job


def rehearse(db, plan, parent, progress):
    if plan.blocked:
        raise ValueError("Resolve the preview warnings before continuing.")
    _fresh(plan)
    job = _snapshot(db, plan, _private(db, plan, parent), progress)
    progress("Replaying verified bundles in a private trial")
    candidate = job / "Trial"
    candidate.mkdir()
    manifest = {}
    for root, (_, files) in zip((job / "First", job / "Second"), plan.signature):
        for name, digest in files:
            rel = "bundles/" + name
            if rel not in manifest:
                manifest[rel] = _copy(root / rel, candidate / rel, digest)
    for index, (path, sha) in enumerate(plan.originals.items()):
        if index % 50 == 0:
            progress(f"Checking original bytes · {index:,} of {len(plan.originals):,}")
        rel = "media/" + path
        sources = [job / label / rel for label in ("First", "Second") if (job / label / rel).is_file()]
        if not sources or any(_digest(src) != sha for src in sources):
            raise ValueError("Missing or damaged original. No shared folder was created.")
        manifest[rel] = _copy(sources[0], candidate / rel, sha)
    with closing(VaultDB(job / "Rehearsal" / "vault.db")) as trial:
        trial.set_settings(
            {
                "archive_pc_name": "Private merge trial",
                "archive_time_zone": db.get_setting("archive_time_zone"),
            }
        )
        (candidate / sync.MARKER).write_text(uuid.uuid4().hex, encoding="ascii")
        trial.set_settings({"sync_folder": str(candidate), "sync_v2_id": sync.read_identity(candidate)})

        def update(stage, done, total):
            progress(stage + (f" · {done:,} of {total:,}" if total else ""))

        result = sync.sync_with_shared_folder(trial, candidate, progress=update)
        if result.bundles_pending or result.messages_deferred or result.bundle_pushed:
            raise ValueError("Incomplete trial. Do not use the trial as a sync location.")
        progress("Checking every merged message key and media link")
        matched = 0
        for jid, ext, sha in trial._conn.execute("""
            SELECT c.jid, m.external_id, m.media_sha256 FROM messages m JOIN chats c ON m.chat_id=c.id
        """):
            if plan.keys.get((jid, ext)) != (sha or ""):
                raise ValueError(
                    "Trial changed a message identity or media link. Review originals separately."
                )
            matched += 1
        if matched != len(plan.keys) or not trial.check_integrity()["ok"]:
            raise ValueError("Trial failed database, count or attachment checks.")
        repeat = sync.sync_with_shared_folder(trial, candidate)
        if (
            repeat.bundles_pulled
            or repeat.bundle_pushed
            or repeat.bundles_pending
            or repeat.messages_deferred
        ):
            raise ValueError("Trial was not repeatable. No shared folder created.")
        pages = sync.readable_archive_path(trial, candidate)
        status = json.loads((candidate / "status" / (pages.name + ".json")).read_bytes())
        if status["total_messages"] != matched or status["index_sha256"] != _digest(pages / "index.json"):
            raise ValueError("Trial archive did not match the merged history.")
    _fresh(plan)
    return job, manifest


def publish(db, plan, job, manifest, destination, progress):
    """Only release files in the server-held manifest. Publish a fresh identity last."""
    _fresh(plan)
    target = _folder(db, destination)
    if any(_overlap(target, path) for path in (*plan.roots, job)):
        raise ValueError("Choose an empty folder separate from the recovery and both originals.")
    if any((p / sync.MARKER).exists() for p in target.parents) or any(target.iterdir()):
        raise ValueError("Choose a new empty folder outside existing vaults.")
    candidate = job / "Trial"
    _plain(candidate)
    size = sum(_plain(candidate / rel).st_size for rel in manifest)
    if shutil.disk_usage(target).free < size + RESERVE:
        raise ValueError("Insufficient space at the new destination.")
    for i, (rel, sha) in enumerate(manifest.items()):
        if i % 25 == 0:
            progress(f"Verifying new shared folder · {i:,} of {len(manifest):,}")
        if _digest(candidate / rel) != sha:
            raise ValueError("Trial changed since verification. Start again.")
        _copy(candidate / rel, target / rel, sha)
    _fresh(plan)
    if {p.as_posix() for p in _inventory(target)} != set(manifest):
        raise ValueError("Unexpected destination changes. Do not connect this folder.")
    for rel, sha in manifest.items():
        if _digest(target / rel) != sha:
            raise ValueError("Destination changed during publication. Do not connect this folder.")
    with (target / sync.MARKER).open("x", encoding="ascii") as marker:
        marker.write(uuid.uuid4().hex)
    return str(target)


class MergeSession:
    """Short-lived, single-use approvals. The caller holds the Vault sync lock."""

    def __init__(self):
        self.pending = None
        self.progress = ""

    def _update(self, text):
        self.progress = text

    def run(self, db, body):
        action = body.get("action")
        if action == "find":
            return {"folders": discover(db)}
        self.progress = ""
        pending, self.pending = self.pending, None
        if action == "backup" and body.get("confirm") is True:
            job = _snapshot(db, None, _private(db, None, body["path"]), self._update)
            return {
                "summary": f"Local recovery verified · {job}\nKeep this private copy offline. No cloud history was merged."
            }
        if action == "preview":
            plan = preview(db, body["first"], body["second"], self._update)
            if plan.blocked:
                return {"summary": plan.summary}
            stage, summary, result = "trial", plan.summary, None
        else:
            if not pending or body.get("confirm") is not True:
                raise ValueError("Preview the two folders and confirm this step first.")
            stage, token, expires, plan, result = pending
            if action != stage or body.get("review") != token or time.monotonic() > expires:
                raise ValueError("Review expired or changed. Compare the folders again.")
            if stage == "trial":
                result = rehearse(db, plan, body["path"], self._update)
                summary = (
                    f"Private trial passed · {len(plan.keys):,} keys. Existing sync settings unchanged.\n"
                    f"Recovery and trial archive saved under {result[0]}\n"
                    "Check the trial before sharing. The new folder will contain both sets of original "
                    "bundles and referenced media, including historical versions."
                )
                stage = "publish"
            else:
                target = publish(db, plan, *result, body["path"], self._update)
                return {
                    "summary": f"New folder verified on this PC · {target}\n"
                    "Neither PC has switched. Wait for cloud delivery, then use Change location "
                    "on one PC at a time. Each PC generates its own readable archive."
                }
        token = secrets.token_hex(24)
        self.pending = (stage, token, time.monotonic() + 3600, plan, result)
        return {"summary": summary, "review": token, "next": stage}
