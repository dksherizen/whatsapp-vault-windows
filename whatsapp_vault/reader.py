"""Small, per-PC discovery records for readers of a paired folder."""
from __future__ import annotations

import hashlib
import json
import socket
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .archive_reuse import ARCHIVE_FORMAT

DEFAULT_ZONE = "America/New_York"
RECENT_DAYS = 14


def zone(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not name or len(name) > 100 or "\\" in name or ":" in name:
        raise ValueError("Choose an IANA time zone such as America/New_York.")
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise ValueError("Unknown time zone. Use an IANA name such as America/New_York.") from None


def preferences(db):
    return {"time_zone": db.get_setting("archive_time_zone") or DEFAULT_ZONE,
            "pc_name": db.get_setting("archive_pc_name") or socket.gethostname() or "My PC"}


def save_preferences(db, name, time_zone):
    if not isinstance(name, str) or not name.strip() or len(name) > 80 or not name.isprintable():
        raise ValueError("Enter a PC name of up to 80 characters.")
    updates = {"archive_pc_name": name.strip(), "archive_time_zone": zone(time_zone).key}
    if db.get_setting("sync_v2_id") and preferences(db)["time_zone"] != time_zone:
        updates["readable_pending"] = "1"
    db.set_settings(updates)
    return preferences(db)


def phone_import(db) -> float | None:
    # Peer syncs, CSV imports and archive refreshes cannot keep the reminder quiet.
    with db._lock:
        row = db._conn.execute(
            "SELECT MAX(finished_at) FROM sync_runs WHERE source='ios_usb' AND status='completed'"
        ).fetchone()
    return row[0]


def reminder_due(db, now=None):
    last = phone_import(db)
    now = time.time() if now is None else now
    notified = float(db.get_setting("last_backup_reminder") or 0)
    return bool(last and now - last > 86400 and now - notified >= 86400)


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z") if stamp else None


def bind_writer(db):
    # A copied local profile must not continue publishing under the source PC's ID.
    # Never put a Windows machine identifier in the shared folder.
    identity = socket.gethostname()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
            identity = winreg.QueryValueEx(key, "MachineGuid")[0]
    except (ImportError, OSError):
        pass
    owner = hashlib.sha256((identity + "\0" + str(db.db_path.resolve())).encode()).hexdigest()
    updates = {}
    previous = db.get_setting("archive_receipts.owner")
    if previous != owner:
        updates["archive_receipts.owner"] = owner
    if not db.get_setting("readable_id") or (previous and previous != owner):
        updates.update(readable_id=uuid.uuid4().hex, readable_pending="1")
    if updates:
        db.set_settings(updates)


def summary(db, pages: Path, today, time_zone):
    """Use only a receipt derived from this PC's own published index."""
    from .ai_archive import _file_digest
    try:
        data = json.loads(db.get_setting("archive_receipts.reader") or "{}")
        if (data.get("archive_format") == ARCHIVE_FORMAT and data.get("pc_id") == pages.name
                and data.get("local_day") == today.isoformat()
                and data.get("time_zone") == time_zone
                and data["index_sha256"] == _file_digest(pages / "index.json")):
            return data
    except (ValueError, KeyError, FileNotFoundError):
        pass
    return None


def publish(db, root, pages, info, report, partial):
    """Last shared write in a pass, even if the archive itself was unchanged."""
    from .ai_archive import _atomic_write_text, _check_target, _file_digest
    path = root / "status" / (pages.name + ".json")
    _check_target(path.parent)
    _check_target(path)
    _check_target(pages / "index.json")
    if _file_digest(pages / "index.json") != info["index_sha256"]:
        raise OSError("The chat index changed during sync. Vault will retry.")
    last_ok = float(db.get_setting("folder_last_success") or 0) if partial else report.synced_at
    doc = dict(info, pc_name=preferences(db)["pc_name"], app_version=__version__,
               archive_path=pages.relative_to(root).as_posix(),
               last_phone_import_at=iso(phone_import(db)), last_sync_at=iso(report.synced_at),
               last_successful_sync_at=iso(last_ok), sync_state="partial" if partial else "complete",
               pending_bundles=report.bundles_pending, deferred_messages=report.messages_deferred,
               cleanup_pending=report.ai_cleanup_pending)
    _atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
