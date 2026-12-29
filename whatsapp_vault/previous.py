"""One-time local migration. Never copy configuration, credentials or sync state."""
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import shutil
import time

from .cloud_sync import _media_path, _matches_sha, _copy_verified_blob
from .db import VaultDB

TABLES = {
    "chats": "id,jid,title,is_group,pinned,sync_enabled,last_message_ts,last_message_preview,message_count,created_at,updated_at",
    "media": "sha256,ext,mime_type,size_bytes,original_name,rel_path,created_at",
    "messages": ("id,chat_id,external_id,fingerprint,sender_jid,sender_name,from_me,timestamp,body,"
                 "message_type,reply_to_external_id,reply_preview,media_sha256,media_caption,reactions_json,source,created_at"),
    "media_enrichments": "sha256,kind,status,summary,transcript,extracted_text,provider,model,updated_at",
}


def previous_root():
    return Path(os.environ["LOCALAPPDATA"]) / "WhatsAppVault"


def _empty(db):
    if db.get_setting("sync_folder") or any(db._conn.execute(
            f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in (*TABLES, "synced_bundles","sync_conflicts")):
        raise ValueError("This one-time import requires an empty, local-only beta vault. Nothing was replaced.")


def import_previous(db: VaultDB, root: Path, progress=None):
    start = time.time()
    root = root.absolute()
    old = root / "vault.db"
    if old.resolve() != old or not old.is_file() or not old.stat().st_size:
        raise ValueError("No previous Vault database found on this PC.")
    if db.db_path.is_relative_to(root) or old.is_relative_to(db.db_path.parent):
        raise ValueError("The two vaults must be separate.")
    with db._lock:
        _empty(db)
    with closing(sqlite3.connect(old.as_uri()+"?mode=ro",uri=True,timeout=15)) as src:
        src.execute("PRAGMA query_only=ON")
        src.execute("BEGIN")
        if src.execute("PRAGMA quick_check").fetchone()[0]!="ok" or src.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("The earlier database did not pass its integrity check.")
        counts={t:src.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
        if not counts["chats"]:
            raise ValueError("The old vault has no chats.")
        size=src.execute("SELECT coalesce(sum(size_bytes),0) FROM media").fetchone()[0]
        external = db.external.binding
        if ((external and shutil.disk_usage(db.media_store.root).free < size + 100_000_000)
                or shutil.disk_usage(db.db_path.parent).free < (0 if external else size) + 4*old.stat().st_size + 100_000_000):
            raise ValueError("Not enough local space for a verified copy.")
        # Fail closed on an interrupted or partial migration. Identical verified
        # blobs may be reused on retry, but no existing file may be overwritten.
        for i,(sha,rel,n) in enumerate(src.execute("SELECT sha256,rel_path,size_bytes FROM media"),1):
            source=_media_path(root/"media",sha,rel)
            dest=_media_path(db.media_store.root,sha,rel)
            if not source.is_file() or source.stat().st_size!=n:
                raise ValueError("A previous original is missing or incomplete. Import stopped.")
            if dest.exists() and not _matches_sha(dest,sha):
                raise ValueError("An existing beta file differs. Nothing was overwritten.")
            _copy_verified_blob(source,dest,sha,outgoing=True)
            if dest.stat().st_size!=n or not _matches_sha(dest,sha):
                raise ValueError("An original did not pass verification.")
            if progress and i%1000==0:progress(i)
        mode=src.execute("SELECT value FROM settings WHERE key='sync_filter_mode'").fetchone()
        with db._savepoint():
            _empty(db)
            for table,columns in TABLES.items():
                slots=",".join("?" for _ in columns.split(","))
                db._conn.executemany(f"INSERT INTO {table}({columns}) VALUES({slots})",
                                     src.execute(f"SELECT {columns} FROM {table}"))
                if db._conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]!=counts[table]:
                    raise RuntimeError("Migration count mismatch.")
            if not mode or mode[0]!="all":
                db._conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('sync_filter_mode','selected')")
            db.rebuild_media_index(db._conn)
            if db._conn.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Import contained invalid references.")
            db._conn.execute("""INSERT INTO sync_runs(source,status,started_at,finished_at,messages_added,media_added)
                              VALUES('previous_vault','completed',?,?,?,?)""",
                              (start,time.time(),counts['messages'],counts['media']))
            db._display_names=None
        return dict(counts,bytes=size)
