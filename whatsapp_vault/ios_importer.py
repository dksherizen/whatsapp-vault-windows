"""Offline iOS ChatStorage.sqlite and iTunes/Apple Devices Manifest.db importer."""

from __future__ import annotations

import errno
import io
import plistlib
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Generic, Iterable, Iterator, Optional, TypeVar

from .db import VaultDB, _needs_sender_name_repair, is_garbled_base64_name, normalize_jid
from .media import MediaReceiptError, StoredMedia, classify_media_kind, guess_mime, valid_media_path, valid_media_receipt
from .media_selection import matches_chat_path, matches_media_path, valid_file_id

# Apple CoreData reference epoch: 2001-01-01T00:00:00Z
APPLE_EPOCH_OFFSET = 978307200.0
SQLITE_MAGIC = b"SQLite format 3\x00"

WHATSAPP_IOS_DOMAINS = (
    "AppDomain-net.whatsapp.WhatsApp",
    "AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
)

ADDRESSBOOK_IOS_DOMAIN = "HomeDomain"
ADDRESSBOOK_IOS_REL_PREFIX = "Library/AddressBook/AddressBook.sqlitedb"
_JID_SUFFIX_RE = re.compile(r"@(?:lid|s\.whatsapp\.net|g\.us|broadcast|c\.us)$", re.IGNORECASE)


def _clean_human_name(val: Any) -> str:
    """Return a clean human display name, rejecting iOS 26 base64 protobuf blobs and raw JIDs."""
    if val is None or isinstance(val, (bytes, bytearray, memoryview)):
        return ""
    s = str(val).strip()
    if not s:
        return ""
    if s.startswith("~"):
        s = s.lstrip("~").strip()
        if not s:
            return ""
    if _JID_SUFFIX_RE.search(s):
        return ""
    if is_garbled_base64_name(s):
        return ""
    return s


def _digits_only(val: Any) -> str:
    if is_garbled_base64_name(str(val or "")):
        return ""
    return re.sub(r"[^\d]", "", str(val or ""))


def _normalize_lid(val: Any) -> str:
    raw = str(val or "").strip()
    if not raw:
        return ""
    if "@" in raw:
        norm = normalize_jid(raw)
        return norm if norm.endswith("@lid") else ""
    digits = _digits_only(raw)
    return f"{digits}@lid" if digits else ""


def _combine_name(*parts: Any) -> str:
    cleaned: list[str] = []
    for p in parts:
        c = _clean_human_name(p)
        if c and c not in cleaned:
            cleaned.append(c)
    return " ".join(cleaned).strip()


def _register_phone_name(phone_digits_names: dict[str, str], raw_phone_or_jid: Any, name: str) -> None:
    """Index a human name by both full E.164 digits and last-10 digits (skipping group & @lid IDs)."""
    clean_name = _clean_human_name(name)
    raw = str(raw_phone_or_jid or "").strip()
    if not clean_name or not raw:
        return
    low = raw.lower()
    if low.endswith("@g.us") or low.endswith("@lid"):
        return
    left = raw.split("@", 1)[0].split(":", 1)[0]
    digits = _digits_only(left)
    if len(digits) < 7:
        return
    phone_digits_names.setdefault(digits, clean_name)
    if len(digits) >= 10:
        phone_digits_names.setdefault(digits[-10:], clean_name)


def _lookup_phone_name(phone_digits_names: dict[str, str], raw_phone_or_jid: Any) -> str:
    raw = str(raw_phone_or_jid or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low.endswith("@g.us") or low.endswith("@lid"):
        return ""
    left = raw.split("@", 1)[0].split(":", 1)[0]
    digits = _digits_only(left)
    if len(digits) < 7:
        return ""
    hit = phone_digits_names.get(digits)
    if hit:
        return hit
    if len(digits) >= 10:
        return phone_digits_names.get(digits[-10:], "")
    return ""


def _harvest_lid_mappings(
    sconn: sqlite3.Connection,
    lid_to_phone: dict[str, str],
    jid_names: dict[str, str],
) -> None:
    """Dynamically inspect any *LID* tables in a SQLite DB and map @lid JIDs to phone JIDs / names."""
    try:
        tables = [
            str(r[0])
            for r in sconn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND UPPER(name) LIKE '%LID%'"
            ).fetchall()
        ]
    except sqlite3.Error:
        return

    for tbl in tables:
        if not re.fullmatch(r"[A-Za-z0-9_]+", tbl):
            continue
        cols_info = sconn.execute(f"PRAGMA table_info({tbl})").fetchall()
        orig_cols = [str(r[1]) for r in cols_info]
        upper_map = {c.upper(): c for c in orig_cols}
        lid_cols = [c for cu, c in upper_map.items() if "LID" in cu]
        phone_cols = [
            c
            for cu, c in upper_map.items()
            if c not in lid_cols
            and any(tok in cu for tok in ("JID", "PHONE", "PN", "WHATSAPPID", "ACCOUNT", "NUMBER"))
        ]
        name_cols = [
            c
            for cu, c in upper_map.items()
            if any(tok in cu for tok in ("PUSHNAME", "FULLNAME", "DISPLAYNAME", "CONTACTNAME", "FIRSTNAME", "NAME"))
            and "TABLE" not in cu
        ]
        if not lid_cols or (not phone_cols and not name_cols):
            continue
        sel_cols = list(dict.fromkeys([*lid_cols, *phone_cols, *name_cols]))
        try:
            rows = sconn.execute(f"SELECT {', '.join(sel_cols)} FROM {tbl}").fetchall()
        except sqlite3.Error:
            continue
        for r in rows:
            row_map = dict(zip(sel_cols, r))
            norm_lid = ""
            for lc in lid_cols:
                cand = _normalize_lid(row_map.get(lc))
                if cand:
                    norm_lid = cand
                    break
            if not norm_lid:
                continue
            for pc in phone_cols:
                pval = str(row_map.get(pc) or "").strip()
                if not pval:
                    continue
                if "@" in pval:
                    norm_p = normalize_jid(pval)
                    if norm_p and not norm_p.endswith("@lid") and not norm_p.endswith("@g.us"):
                        lid_to_phone.setdefault(norm_lid, norm_p)
                        break
                else:
                    digits = _digits_only(pval)
                    if len(digits) >= 7:
                        lid_to_phone.setdefault(norm_lid, f"{digits}@s.whatsapp.net")
                        break
            for nc in name_cols:
                cn = _clean_human_name(row_map.get(nc))
                if cn:
                    jid_names.setdefault(norm_lid, cn)
                    break


def _build_contact_maps(
    conn: sqlite3.Connection,
    sqlite_path: Path,
    chat_cols: set[str],
    *,
    include_sidecars: bool = True,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Build (jid_names, phone_digits_names, lid_to_phone) from all available iOS contact & LID sources."""
    jid_names: dict[str, str] = {}
    phone_digits_names: dict[str, str] = {}
    lid_to_phone: dict[str, str] = {}

    # 1. ContactsV2.sqlite -> ZWAADDRESSBOOKCONTACT (+ any *LID* tables)
    contacts_db = sqlite_path.parent / "ContactsV2.sqlite"
    if include_sidecars and contacts_db.is_file() and _is_sqlite_file(contacts_db):
        try:
            cconn = sqlite3.connect(str(contacts_db))
            cconn.row_factory = sqlite3.Row
            try:
                c_cols = _table_columns(cconn, "ZWAADDRESSBOOKCONTACT")
                if c_cols:
                    want = (
                        "ZWHATSAPPID",
                        "ZJID",
                        "ZLID",
                        "ZPHONENUMBER",
                        "ZFULLNAME",
                        "ZFIRSTNAME",
                        "ZLASTNAME",
                        "ZGIVENNAME",
                        "ZFAMILYNAME",
                        "ZHIGHLIGHTEDNAME",
                        "ZORGANIZATION",
                    )
                    present = [c for c in want if c in c_cols]
                    if present:
                        for crow in cconn.execute(
                            f"SELECT {', '.join(present)} FROM ZWAADDRESSBOOKCONTACT"
                        ):
                            row_d = dict(crow)
                            best_name = (
                                _clean_human_name(row_d.get("ZFULLNAME"))
                                or _combine_name(row_d.get("ZFIRSTNAME"), row_d.get("ZLASTNAME"))
                                or _combine_name(row_d.get("ZGIVENNAME"), row_d.get("ZFAMILYNAME"))
                                or _clean_human_name(row_d.get("ZHIGHLIGHTEDNAME"))
                                or _clean_human_name(row_d.get("ZORGANIZATION"))
                            )
                            raw_wa = str(row_d.get("ZWHATSAPPID") or row_d.get("ZJID") or "").strip()
                            raw_lid = str(row_d.get("ZLID") or "").strip()
                            raw_phone = str(row_d.get("ZPHONENUMBER") or "").strip()

                            norm_wa = normalize_jid(raw_wa) if raw_wa else ""
                            norm_lid = _normalize_lid(raw_lid)
                            if not norm_lid and norm_wa.endswith("@lid"):
                                norm_lid = norm_wa

                            phone_target = ""
                            if norm_wa and not norm_wa.endswith("@lid") and not norm_wa.endswith("@g.us"):
                                phone_target = norm_wa
                            elif raw_phone:
                                digits = _digits_only(raw_phone)
                                if len(digits) >= 7:
                                    phone_target = f"{digits}@s.whatsapp.net"

                            if norm_lid and phone_target:
                                lid_to_phone.setdefault(norm_lid, phone_target)

                            if best_name:
                                if norm_wa:
                                    jid_names[norm_wa] = best_name
                                    _register_phone_name(phone_digits_names, norm_wa, best_name)
                                if norm_lid:
                                    jid_names[norm_lid] = best_name
                                if raw_phone:
                                    _register_phone_name(phone_digits_names, raw_phone, best_name)
                _harvest_lid_mappings(cconn, lid_to_phone, jid_names)
            finally:
                cconn.close()
        except Exception:
            pass

    # 2. iPhone AddressBook.sqlitedb (ABPerson + ABMultiValue where property = 3 phone numbers)
    addressbook_db = sqlite_path.parent / "AddressBook.sqlitedb"
    if include_sidecars and addressbook_db.is_file() and _is_sqlite_file(addressbook_db):
        try:
            aconn = sqlite3.connect(str(addressbook_db))
            aconn.row_factory = sqlite3.Row
            try:
                p_cols = _table_columns(aconn, "ABPERSON")
                mv_cols = _table_columns(aconn, "ABMULTIVALUE")
                if p_cols and mv_cols and {"RECORD_ID", "PROPERTY", "VALUE"}.issubset(mv_cols):
                    sel_p = ["ROWID"]
                    for col in ("FIRST", "LAST", "MIDDLE", "NICKNAME", "ORGANIZATION"):
                        if col in p_cols:
                            sel_p.append(col)
                    person_names: dict[int, str] = {}
                    for prow in aconn.execute(f"SELECT {', '.join(sel_p)} FROM ABPerson"):
                        pd = {k.upper(): prow[k] for k in prow.keys()}
                        pname = (
                            _combine_name(pd.get("FIRST"), pd.get("LAST"))
                            or _clean_human_name(pd.get("NICKNAME"))
                            or _clean_human_name(pd.get("ORGANIZATION"))
                        )
                        if pname:
                            person_names[int(pd["ROWID"])] = pname
                    for mv in aconn.execute(
                        "SELECT record_id, value FROM ABMultiValue WHERE property = 3 AND value IS NOT NULL"
                    ):
                        rid = int(mv["record_id"])
                        pname = person_names.get(rid, "")
                        if pname:
                            _register_phone_name(phone_digits_names, mv["value"], pname)
            finally:
                aconn.close()
        except Exception:
            pass

    # 3. LIDAccount.sqlite + any *LID* mapping tables inside ChatStorage.sqlite
    lid_db = sqlite_path.parent / "LIDAccount.sqlite"
    if include_sidecars and lid_db.is_file() and _is_sqlite_file(lid_db):
        try:
            lconn = sqlite3.connect(str(lid_db))
            try:
                _harvest_lid_mappings(lconn, lid_to_phone, jid_names)
            finally:
                lconn.close()
        except Exception:
            pass
    _harvest_lid_mappings(conn, lid_to_phone, jid_names)

    # 4. ChatStorage.sqlite -> ZWAPROFILEPUSHNAME (works for both @s.whatsapp.net and @lid)
    push_cols = _table_columns(conn, "ZWAPROFILEPUSHNAME")
    if push_cols and {"ZJID", "ZPUSHNAME"}.issubset(push_cols):
        for prow in conn.execute("SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME"):
            pn = _clean_human_name(prow["ZPUSHNAME"])
            pj = normalize_jid(str(prow["ZJID"] or ""))
            if pj and pn:
                jid_names.setdefault(pj, pn)
                _register_phone_name(phone_digits_names, pj, pn)

    # 5. ChatStorage.sqlite -> ZWACHATSESSION (1:1 chat partner names for @s.whatsapp.net and @lid)
    if {"ZCONTACTJID", "ZPARTNERNAME"}.issubset(chat_cols):
        for srow in conn.execute("SELECT ZCONTACTJID, ZPARTNERNAME FROM ZWACHATSESSION"):
            sn = _clean_human_name(srow["ZPARTNERNAME"])
            sj = normalize_jid(str(srow["ZCONTACTJID"] or ""))
            if sj and not sj.endswith("@g.us") and sn:
                jid_names.setdefault(sj, sn)
                _register_phone_name(phone_digits_names, sj, sn)

    return jid_names, phone_digits_names, lid_to_phone

IOS_MESSAGE_TYPE_MAP = {
    0: "text",
    1: "image",
    2: "video",
    3: "voice",
    4: "document",
    5: "location",
    6: "system",
    7: "text",
    8: "document",
    11: "video",
    14: "system",
    15: "sticker",
}

ENCRYPTED_PASSWORD_REQUIRED_MSG = (
    "This iPhone backup is encrypted. Enter your iPhone Backup Password "
    "and retry Preview chats and attachments or Import all without USB. "
    "No USB re-transfer is needed. "
    "Vault only saves passwords in Windows Credential Manager when you ask it to."
)

INCORRECT_PASSPHRASE_MSG = (
    "Incorrect iPhone backup password. Double-check your encrypted backup password and try again."
)

MISSING_DECRYPT_LIB_MSG = (
    "Encrypted iPhone backup support requires `iphone-backup-decrypt` "
    "(`pip install iphone-backup-decrypt`)."
)


@dataclass
class ImportReport:
    source: str
    chats_processed: int = 0
    messages_added: int = 0
    messages_skipped: int = 0
    media_added: int = 0
    media_deduped: int = 0
    kept_bytes: int = 0
    discarded_files: int = 0
    detail: str = ""
    media_omitted: int = 0
    media_unavailable: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "chats_processed": self.chats_processed,
            "messages_added": self.messages_added,
            "messages_skipped": self.messages_skipped,
            "media_added": self.media_added,
            "media_deduped": self.media_deduped,
            "media_omitted": self.media_omitted,
            "media_unavailable": self.media_unavailable,
            "kept_bytes": self.kept_bytes,
            "discarded_files": self.discarded_files,
            "detail": self.detail,
        }


def apple_ts_to_unix(value: Any) -> float:
    """Convert an Apple CoreData timestamp (seconds since 2001-01-01) to Unix epoch."""
    if value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    # Already a plausible Unix timestamp (post-2010)?
    if num > 1_262_304_000:
        return num
    return num + APPLE_EPOCH_OFFSET


def _is_sqlite_file(path: Path) -> bool:
    """Return True if path begins with the standard 16-byte SQLite 3 magic header."""
    try:
        with Path(path).open("rb") as f:
            return f.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def is_ios_backup_encrypted(backup_dir: Path) -> bool:
    """Return True if an iOS backup folder is Apple-encrypted.

    Checks Manifest.plist (`IsEncrypted`) first, and falls back to verifying whether
    Manifest.db lacks the plaintext SQLite 3 file magic header.
    """
    bdir = Path(backup_dir)
    plist_path = bdir / "Manifest.plist"
    if plist_path.is_file():
        try:
            with plist_path.open("rb") as f:
                plist = plistlib.load(f)
            if isinstance(plist, dict) and "IsEncrypted" in plist:
                return bool(plist.get("IsEncrypted"))
        except Exception:
            pass

    manifest_db = bdir / "Manifest.db"
    if manifest_db.is_file():
        return not _is_sqlite_file(manifest_db)
    return False


@contextmanager
def _open_encrypted_backup(
    backup_dir: Path,
    backup_password: Optional[str],
) -> Iterator[tuple[Any, type[Exception]]]:
    """Open an Apple-encrypted iOS backup in memory and ensure temp cleanup on exit."""
    if not backup_password:
        raise ValueError(ENCRYPTED_PASSWORD_REQUIRED_MSG)

    try:
        from iphone_backup_decrypt import EncryptedBackup
        from iphone_backup_decrypt.exceptions import IncorrectPassphraseError
    except ImportError as exc:
        raise RuntimeError(MISSING_DECRYPT_LIB_MSG) from exc

    eb: Any = None
    try:
        eb = EncryptedBackup(backup_directory=str(backup_dir), passphrase=backup_password)
        yield eb, IncorrectPassphraseError
    except IncorrectPassphraseError as exc:
        raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
    finally:
        if eb is not None:
            cleanup = getattr(eb, "_cleanup", None)
            if callable(cleanup):
                try:
                    cleanup()
                except Exception:
                    pass


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r[1]).upper() for r in rows}
    except sqlite3.Error:
        return set()


_MediaRef = TypeVar("_MediaRef")
_EncryptedRef = tuple[str, str, str, Optional[bytes]]


class _ManifestMedia(Generic[_MediaRef]):
    """Index exact paths and their iOS aliases. Never choose a collision by row order."""

    def __init__(self) -> None:
        self.paths: dict[str, Optional[_MediaRef]] = {}
        self.basenames: dict[str, Optional[_MediaRef]] = {}

    def add(self, path: str, ref: _MediaRef) -> None:
        # Accept ChatStorage paths relative to either Message/ or Message/Media/.
        keys = {path, path.removeprefix("message/"), path.removeprefix("message/media/")}
        for key in keys:
            if self.paths.setdefault(key, ref) != ref:
                self.paths[key] = None
        name = Path(path).name
        if self.basenames.setdefault(name, ref) != ref:
            self.basenames[name] = None

    def lookup(self, local_path: str, *, selected: bool) -> Optional[_MediaRef]:
        path = local_path.replace("\\", "/").lstrip("/").lower()
        if not path or ".." in path.split("/"):
            return None
        for key in (path, "message/" + path, path.removeprefix("media/"), path.removeprefix("message/media/")):
            if key in self.paths:
                return self.paths[key]
        # A unique surviving basename can still belong to an excluded chat.
        return None if selected else self.basenames.get(Path(path).name)


def _safe_media_lookup(
    media_root: Path, local_path: str, *, fallback: Optional[dict[str, Optional[Path]]]
) -> Optional[Path]:
    """Locate a media file referenced by ZWAMEDIAITEM.ZMEDIALOCALPATH safely."""
    if not media_root or not local_path:
        return None
    root = media_root.resolve()
    cleaned = local_path.replace("\\", "/").lstrip("/")
    if ".." in Path(cleaned).parts:
        return None

    candidates = [
        root / cleaned,
        root / "Message" / cleaned,
        root / "Media" / cleaned,
    ]
    # Also strip leading "Media/" if caller already passed .../Media
    if cleaned.lower().startswith("media/"):
        stripped = cleaned[6:]
        candidates.append(root / stripped)
    if cleaned.lower().startswith("message/media/"):
        stripped = cleaned[14:]
        candidates.append(root / stripped)

    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(root) and resolved.is_file():
            return resolved

    # Only unrestricted imports may recover relocated files by name. Build this
    # index lazily once per import and treat names literally, including glob syntax.
    if fallback is None:
        return None
    if not fallback:
        fallback[""] = None  # Mark even an empty tree as scanned.
        for hit in root.rglob("*"):
            try:
                if hit.is_file() and hit.resolve().is_relative_to(root):
                    key = hit.name.lower()
                    fallback[key] = None if key in fallback else hit.resolve()
            except (OSError, RuntimeError):
                continue
    return fallback.get(Path(cleaned).name.lower())


def _copy_sqlite_with_wal(src_db: Path, temp_dir: Path) -> Path:
    """Copy a SQLite DB along with any sibling -wal / -shm files for safe read-only access."""
    dst = temp_dir / src_db.name
    shutil.copy2(src_db, dst)
    for suffix in ("-wal", "-shm"):
        sib = Path(str(src_db) + suffix)
        if sib.is_file():
            shutil.copy2(sib, Path(str(dst) + suffix))
    return dst


_ManifestRow = dict[str, Any]
_CHAT_FILES = {"chatstorage.sqlite", "chatstorage.sqlite-wal", "chatstorage.sqlite-shm"}
_CONTACT_FILES = {
    (base + suffix).lower(): base + suffix
    for base in ("ContactsV2.sqlite", "LIDAccount.sqlite", "AddressBook.sqlitedb")
    for suffix in ("", "-wal", "-shm")
}


def _manifest_path(row: _ManifestRow) -> str:
    return row["relativePath"].replace("\\", "/").lstrip("/").lower()


def _query_manifest_whatsapp_rows(
    manifest_db_path: Path, *, preview: bool = False, include_file_blob: bool = False
) -> tuple[int, list[_ManifestRow]]:
    """Only encrypted media import needs the per-file binary metadata."""
    if not _is_sqlite_file(manifest_db_path):
        raise ValueError(ENCRYPTED_PASSWORD_REQUIRED_MSG)
    try:
        uri = manifest_db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            placeholders = ",".join("?" for _ in WHATSAPP_IOS_DOMAINS)
            where = f"domain IN ({placeholders})"
            params = list(WHATSAPP_IOS_DOMAINS)
            if preview:
                # Filter before materializing rows or probing hashed files on disk.
                where += " AND (relativePath LIKE '%ChatStorage.sqlite' OR relativePath LIKE '%ChatStorage.sqlite-wal')"
                total_files = 0  # Previews do not report discarded files.
            else:
                where += " OR (domain = ? AND relativePath LIKE ?)"
                params.extend([ADDRESSBOOK_IOS_DOMAIN, f"{ADDRESSBOOK_IOS_REL_PREFIX}%"])
                total_files = conn.execute("SELECT COUNT(*) FROM Files").fetchone()[0]
            blob = "file" if include_file_blob and "FILE" in _table_columns(conn, "Files") else "NULL"
            rows = conn.execute(f"SELECT fileID, domain, relativePath, {blob} FROM Files WHERE {where}", params)
            return total_files, [
                {"fileID": str(fid or ""), "domain": str(domain or ""), "relativePath": str(path or ""), "file": meta}
                for fid, domain, path, meta in rows
            ]
    except sqlite3.DatabaseError as exc:
        if "not a database" in str(exc).lower():
            raise ValueError(ENCRYPTED_PASSWORD_REQUIRED_MSG) from exc
        raise


def _stage_chatstorage(
    rows: list[_ManifestRow], backup_dir: Path, tmp_dir: Path,
    encrypted: Optional[tuple[Any, type[Exception]]] = None,
) -> Path:
    """Use the same database and its own committed WAL for preview and import."""
    candidates = []
    logs = {}
    for row in rows:
        path = _manifest_path(row)
        name = path.rsplit("/", 1)[-1]
        if "media" in path.split("/")[:-1]:
            continue  # A received document can itself be named ChatStorage.sqlite.
        if name == "chatstorage.sqlite-wal":
            logs.setdefault((row["domain"], path), []).append(row)
        elif name == "chatstorage.sqlite":
            present = _locate_itunes_file(backup_dir, row["fileID"]) is not None
            if present or encrypted:
                # Some decryption providers resolve payloads themselves.
                rank = (not present, "shared" not in row["domain"].lower(), path.count("/"), path, row["fileID"])
                candidates.append((rank, row))
    if not candidates:
        raise FileNotFoundError("No WhatsApp ChatStorage.sqlite found inside Manifest.db for this backup folder.")
    _, main = min(candidates, key=lambda pair: pair[0])
    matching = logs.get((main["domain"], _manifest_path(main) + "-wal"), [])
    if len({row["fileID"] for row in matching}) > 1:
        raise ValueError("Conflicting ChatStorage.sqlite-wal files. Choose a consistent backup.")
    wal = matching[0] if matching else None
    staged = tmp_dir / "ChatStorage.sqlite"
    # SQLite reconstructs the shared memory index from the WAL in our private
    # staging directory. Never copy a potentially stale -shm from the backup.
    for row, dst in ((main, staged), (wal, tmp_dir / "ChatStorage.sqlite-wal")):
        if row is None:
            continue
        if encrypted:
            eb, wrong_pw_exc = encrypted
            try:
                eb.extract_file(
                    relative_path=row["relativePath"], domain_like=row["domain"], output_filename=str(dst)
                )
            except wrong_pw_exc as exc:
                raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
            except FileNotFoundError as exc:
                raise FileNotFoundError(f"Backup is incomplete. Restore {dst.name} and try again.") from exc
        else:
            src = _locate_itunes_file(backup_dir, row["fileID"])
            if src:
                shutil.copyfile(src, dst)
        if not dst.is_file():
            raise FileNotFoundError(f"Backup is incomplete. Restore {dst.name} and try again.")
    return staged


def _safe_backup_entry(path: Path, *, directory: bool = False) -> bool:
    """A missing entry is distinct from one that redirects outside the backup."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Unsafe backup entry. Choose a regular local backup.")
    return True


def _selected_payload(backup_dir: Path, file_id: str) -> Optional[Path]:
    # Call only after checking the Apple identifier against domain and path.
    if not isinstance(file_id, str) or not re.fullmatch("[0-9a-f]{40}", file_id):
        raise ValueError("Invalid backup file identifier.")
    shard = backup_dir / file_id[:2]
    if _safe_backup_entry(shard, directory=True) and _safe_backup_entry(shard / file_id):
        return shard / file_id
    flat = backup_dir / file_id
    return flat if _safe_backup_entry(flat) else None


def _require_stable_manifest(path: Path) -> None:
    # SQLite's immutable mode ignores outstanding transactions. Refuse those
    # backups instead of reading an older view or creating new sidecars.
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if _safe_backup_entry(sidecar) and sidecar.stat().st_size:
            raise ValueError("The Apple backup has pending changes. Finish the backup and review it again.")


def stage_selected_chatstorage(
    manifest_path: Path, backup_dir: Path, tmp_dir: Path,
    encrypted: Optional[tuple[Any, type[Exception]]] = None,
    *, immutable: bool = False,
) -> Path:
    """Stage only recognized Apple database paths for a media plan or its import."""
    rows = []
    seen = set()
    if immutable:
        _require_stable_manifest(backup_dir / "Manifest.db")
        if manifest_path != backup_dir / "Manifest.db":
            _require_stable_manifest(manifest_path)
    mode = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    with closing(sqlite3.connect(manifest_path.resolve().as_uri() + mode, uri=True)) as conn:
        # The encrypted provider looks up an exact relative path and uses
        # case-insensitive LIKE for domains. Reject redirects matching either.
        flags = "flags" if "FLAGS" in _table_columns(conn, "Files") else "1"
        entries = conn.execute(
            f"""SELECT fileID, domain, relativePath, {flags} FROM Files
               WHERE ((domain LIKE ? OR domain LIKE ?)
                       AND relativePath IN ('ChatStorage.sqlite', 'ChatStorage.sqlite-wal'))
                  OR (domain LIKE ? AND relativePath IN ('Documents/ChatStorage.sqlite',
                                                        'Documents/ChatStorage.sqlite-wal'))""",
            (*WHATSAPP_IOS_DOMAINS, WHATSAPP_IOS_DOMAINS[0]),
        )
        for fid, domain, relative, flag in entries:
            key = (domain, relative)
            if flag != 1 or key in seen or not valid_file_id(domain, relative, fid):
                raise ValueError("Invalid or conflicting ChatStorage database entry in Manifest.db.")
            seen.add(key)
            _selected_payload(backup_dir, fid)
            rows.append({"fileID": fid, "domain": domain, "relativePath": relative})
    return _stage_chatstorage(rows, backup_dir, tmp_dir, encrypted)


def _stage_messages_only(
    backup_dir: Path, tmp_dir: Path, *, encrypted: bool, backup_password: Optional[str]
) -> Path:
    """Share the narrow manifest query and WAL handling between preview and text-only import."""
    if not encrypted:
        _, rows = _query_manifest_whatsapp_rows(backup_dir / "Manifest.db", preview=True)
        return _stage_chatstorage(rows, backup_dir, tmp_dir)

    with _open_encrypted_backup(backup_dir, backup_password) as (eb, wrong_pw_exc):
        tmp_manifest = tmp_dir / "Manifest.db"
        try:
            eb.save_manifest_file(str(tmp_manifest))
        except wrong_pw_exc as exc:
            raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
        _, rows = _query_manifest_whatsapp_rows(tmp_manifest, preview=True)
        return _stage_chatstorage(rows, backup_dir, tmp_dir, (eb, wrong_pw_exc))


def _extract_encrypted_chatstorage_set(
    eb: Any,
    wrong_pw_exc: type[Exception],
    rows: list[_ManifestRow],
    tmp_dir: Path,
    backup_dir: Path,
) -> tuple[Path, _ManifestMedia[_EncryptedRef]]:
    staged_db = _stage_chatstorage(rows, backup_dir, tmp_dir, (eb, wrong_pw_exc))
    sidecar_metas: dict[str, tuple[str, str]] = {}
    media_index = _ManifestMedia[_EncryptedRef]()
    for row in rows:
        path = _manifest_path(row)
        name = path.rsplit("/", 1)[-1]
        if name in _CHAT_FILES:
            continue
        domain = row["domain"]
        out_name = _CONTACT_FILES.get(name)
        if out_name:
            if out_name not in sidecar_metas or "shared" in domain.lower():
                sidecar_metas[out_name] = (row["relativePath"], domain)
        elif path and domain in WHATSAPP_IOS_DOMAINS:
            media_index.add(path, (row["relativePath"], domain, row["fileID"], row["file"]))

    # Optional sidecar SQLite files (best-effort; may be empty or absent)
    for out_name, meta in sidecar_metas.items():
        if not meta:
            continue
        try:
            eb.extract_file(
                relative_path=meta[0],
                domain_like=meta[1],
                output_filename=str(tmp_dir / out_name),
            )
        except wrong_pw_exc as exc:
            raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
        except (FileNotFoundError, ValueError, OSError):
            pass

    return staged_db, media_index


def _preview_from_chatstorage_db(staged: Path, source_kind: str, target: Path, encrypted: bool) -> dict[str, Any]:
    """Read chat list & counts from an already-accessible ChatStorage.sqlite file."""
    if not _is_sqlite_file(staged):
        raise ValueError(
            "This ChatStorage.sqlite file appears to be encrypted or is not a valid SQLite database. "
            "For encrypted iPhone backups, select the backup folder containing Manifest.plist & Manifest.db "
            "and enter your iPhone Backup Password."
        )

    chats_out: list[dict[str, Any]] = []
    total_messages = 0
    conn = sqlite3.connect(str(staged))
    conn.row_factory = sqlite3.Row
    try:
        chat_cols = _table_columns(conn, "ZWACHATSESSION")
        msg_cols = _table_columns(conn, "ZWAMESSAGE")
        if not chat_cols or not msg_cols:
            raise ValueError(
                "Invalid iOS WhatsApp database: missing ZWACHATSESSION or ZWAMESSAGE tables."
            )

        counts: dict[int, tuple[int, float]] = {}
        date_expr = "MAX(ZMESSAGEDATE)" if "ZMESSAGEDATE" in msg_cols else "0"
        if "ZCHATSESSION" in msg_cols:
            for mr in conn.execute(
                f"SELECT ZCHATSESSION AS sid, COUNT(*) AS cnt, {date_expr} AS last_dt "
                "FROM ZWAMESSAGE WHERE ZCHATSESSION IS NOT NULL GROUP BY ZCHATSESSION"
            ):
                counts[int(mr["sid"])] = (
                    int(mr["cnt"] or 0),
                    apple_ts_to_unix(mr["last_dt"]) if mr["last_dt"] is not None else 0.0,
                )

        s_cols = ["Z_PK"]
        for col in ("ZCONTACTJID", "ZPARTNERNAME", "ZSESSIONTYPE"):
            s_cols.append(col if col in chat_cols else f"NULL AS {col}")
        for row in conn.execute(f"SELECT {', '.join(s_cols)} FROM ZWACHATSESSION"):
            pk = int(row["Z_PK"])
            raw_jid = row["ZCONTACTJID"] or f"chat-{pk}@s.whatsapp.net"
            norm = normalize_jid(raw_jid)
            is_group = norm.endswith("@g.us") or (row["ZSESSIONTYPE"] == 1)
            title = (row["ZPARTNERNAME"] or "").strip() or norm.split("@", 1)[0]
            cnt, last_ts = counts.get(pk, (0, 0.0))
            total_messages += cnt
            chats_out.append({
                "chat_id": pk,
                "jid": norm,
                "name": title,
                "is_group": bool(is_group),
                "message_count": cnt,
                "last_message_at": last_ts,
            })
    finally:
        conn.close()

    chats_out.sort(key=lambda c: (-float(c["last_message_at"]), -int(c["message_count"]), c["name"].lower()))
    return {
        "source_kind": source_kind,
        "source_path": str(target),
        "encrypted": encrypted,
        "total_chats": len(chats_out),
        "total_messages": total_messages,
        "chats": chats_out,
    }


def preview_ios_chats(
    source_path: Path,
    backup_password: Optional[str] = None,
) -> dict[str, Any]:
    """Fast read-only preview of chats inside a ChatStorage.sqlite or iTunes/Apple Devices backup folder.

    Supports both unencrypted and Apple-encrypted iOS backup folders (using RAM-only `backup_password`).
    """
    target = Path(source_path).expanduser().resolve()
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {target}")

    if target.is_dir() and (target / "Manifest.db").is_file():
        encrypted = is_ios_backup_encrypted(target)
        with tempfile.TemporaryDirectory(prefix="wavault-preview-") as tmp:
            staged = _stage_messages_only(target, Path(tmp), encrypted=encrypted, backup_password=backup_password)
            return _preview_from_chatstorage_db(staged, "itunes_backup", target, encrypted=encrypted)

    if target.is_dir() and (target / "ChatStorage.sqlite").is_file():
        sqlite_src = target / "ChatStorage.sqlite"
    elif target.is_file() and target.suffix.lower() in (".sqlite", ".db", ".sqlite3"):
        sqlite_src = target
    else:
        raise ValueError(
            "Preview supports an iTunes/Apple Devices backup folder (with Manifest.db) or a ChatStorage.sqlite file."
        )

    with tempfile.TemporaryDirectory(prefix="wavault-preview-") as tmp:
        staged = _copy_sqlite_with_wal(sqlite_src, Path(tmp))
        return _preview_from_chatstorage_db(staged, "ios_sqlite", target, encrypted=False)


def _message_cursor(
    conn: sqlite3.Connection, msg_cols: set[str], media_cols: set[str], scope: str
) -> sqlite3.Cursor:
    """Stream optional Core Data relationships without retaining archive-wide dictionaries."""
    columns = (
        "ZCHATSESSION", "ZSTANZAID", "ZISFROMME", "ZMESSAGEDATE", "ZTEXT",
        "ZMESSAGETYPE", "ZFROMJID", "ZPUSHNAME", "ZGROUPMEMBER", "ZGROUPEVENTTYPE",
    )
    fields = [f"m.{c}" if c in msg_cols else f"NULL AS {c}" for c in columns]
    joins = []
    # A stale parent key must never pull another chat's text into a reply preview.
    stanza = preview = path = caption = "NULL"
    if "ZPARENTMESSAGE" in msg_cols:
        joins.append("LEFT JOIN ZWAMESSAGE p ON p.Z_PK = m.ZPARENTMESSAGE AND p.ZCHATSESSION = m.ZCHATSESSION")
        if "ZSTANZAID" in msg_cols:
            stanza = "p.ZSTANZAID"
        if "ZTEXT" in msg_cols:
            preview = "substr(p.ZTEXT, 1, 140)"
    if "ZMEDIAITEM" in msg_cols and "Z_PK" in media_cols:
        joins.append("LEFT JOIN ZWAMEDIAITEM a ON a.Z_PK = m.ZMEDIAITEM")
        if "ZMEDIALOCALPATH" in media_cols:
            path = "a.ZMEDIALOCALPATH"
        if "ZTITLE" in media_cols:
            caption = "a.ZTITLE"
    order = "m.ZMESSAGEDATE, m.Z_PK" if "ZMESSAGEDATE" in msg_cols else "m.Z_PK"
    return conn.execute(
        f"""SELECT {', '.join(fields)}, {stanza} AS parent_stanza, {preview} AS parent_text,
                   {path} AS local_path, {caption} AS caption
            FROM ZWAMESSAGE m {' '.join(joins)} {scope}
            ORDER BY {order}"""
    )


_MAX_DIRECT_DECRYPT = 16 * 1024 * 1024
_INVALID_FILE_METADATA = (ValueError, LookupError, AttributeError, OverflowError, plistlib.InvalidFileException)


class _SelectedMedia:
    """Resolve only file IDs reached from an included message and authorized by its plan."""

    def __init__(
        self, db: VaultDB, manifest: sqlite3.Connection, backup_dir: Path, tmp_dir: Path,
        mapping: dict[str, str], encrypted: Optional[tuple[Any, type[Exception]]],
        *, primary_manifest: sqlite3.Connection | None = None,
        original_checks: dict[str, tuple[int, bytes]] | None = None,
    ):
        self.db = db
        self.manifest = manifest
        self.backup_dir = backup_dir
        self.tmp_dir = tmp_dir
        self.mapping = mapping
        self.encrypted = encrypted
        self.primary_manifest = primary_manifest
        self.original_checks = original_checks
        self.cache: dict[str, tuple[str, Optional[StoredMedia]]] = {}
        columns = _table_columns(manifest, "Files")
        self.flags = "flags" if "FLAGS" in columns else "1"
        self.has_blob = "FILE" in columns
        self.both_have_flags = (
            primary_manifest is not None and "FLAGS" in columns
            and "FLAGS" in _table_columns(primary_manifest, "Files")
        )

    def resolve(self, chat_jid: str, local_rel: str) -> Optional[StoredMedia]:
        fid = self.mapping[local_rel]
        if not matches_chat_path(chat_jid, local_rel):
            return None
        if not isinstance(fid, str) or not re.fullmatch("[0-9a-f]{40}", fid):
            return None
        if fid in self.cache:
            relative, stored = self.cache[fid]
            return stored if matches_media_path(local_rel, relative) else None

        expected = None
        if self.primary_manifest is not None:
            expected = self.original_checks.get(fid) if self.original_checks is not None else None
            if not self.both_have_flags or not valid_media_receipt(expected):
                return None

        # Recheck the current message's file before querying a second backup.
        # A different domain, path, file type or duplicate row is not a match.
        query = f"SELECT fileID, domain, relativePath, {self.flags} FROM Files WHERE fileID = ? LIMIT 2"
        rows = (self.primary_manifest or self.manifest).execute(query, (fid,)).fetchall()
        if len(rows) != 1:
            return None
        actual, domain, relative, flag = rows[0]
        if actual != fid or flag != 1 or not valid_file_id(domain, relative, fid):
            return None
        if not matches_media_path(local_rel, relative):
            return None
        if self.primary_manifest is not None and self.manifest.execute(query, (fid,)).fetchall() != rows:
            return None
        try:
            payload = _selected_payload(self.backup_dir, fid)
            size = payload.stat().st_size if payload else 0
        except (OSError, ValueError):
            payload, size = None, 0
        stored = None
        if size > 0 and payload is not None:
            # Don't retain the original filename, which can itself be sensitive.
            mime = guess_mime(relative)
            try:
                if self.encrypted:
                    stored = self._store_encrypted(fid, domain, relative, mime, size, expected)
                elif expected is None or size == expected[0]:
                    try:
                        stream = payload.open("rb")
                    except OSError:
                        pass
                    else:
                        with stream:
                            stored = self.db.media_store.store_stream(stream, mime_type=mime, expected=expected)
            except MediaReceiptError:
                # This attachment is unavailable. Other messages may still be
                # recoverable. Destination errors (e.g. a full disk) propagate.
                stored = None
        self.cache[fid] = (relative, stored)
        return stored

    def _store_encrypted(
        self, fid: str, domain: str, relative: str, mime: str, size: int, expected: tuple[int, bytes] | None,
    ) -> Optional[StoredMedia]:
        assert self.encrypted
        provider, wrong_password = self.encrypted
        if self.has_blob:
            # The manifest's per-file metadata can be large. Fetch it only after
            # validating the exact selected file and confirming that it exists.
            direct = size <= _MAX_DIRECT_DECRYPT and callable(getattr(provider, "_decrypt_inner_file", None))
            projection = "file" if direct else "1"
            metadata = self.manifest.execute(
                f"SELECT {projection} FROM Files WHERE fileID = ? "
                "AND typeof(file) = 'blob' AND length(file) BETWEEN 1 AND 524288", (fid,)
            ).fetchone()
            if not metadata:
                return None
            if direct:
                try:
                    data = provider._decrypt_inner_file(file_id=fid, file_bplist=metadata[0])
                except wrong_password as exc:
                    raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
                except _INVALID_FILE_METADATA + (OSError,):
                    return None
                except (TypeError, MemoryError):
                    pass  # Use the public streaming API if the provider signature changed or RAM is limited.
                else:
                    if isinstance(data, (bytes, bytearray)) and data:
                        return self.db.media_store.store_stream(io.BytesIO(data), mime_type=mime, expected=expected)
                    return None

        # Match the public API exactly, including its case-insensitive domain
        # lookup. Neither approved domain contains SQL wildcard characters.
        matches = self.manifest.execute(
            f"SELECT fileID FROM Files WHERE domain LIKE ? AND relativePath = ? AND {self.flags} = 1 LIMIT 2",
            (domain, relative),
        ).fetchall()
        if matches != [(fid,)]:
            return None
        temporary = self.tmp_dir / "attachment.bin"
        try:
            try:
                provider.extract_file(relative_path=relative, domain_like=domain, output_filename=str(temporary))
            except wrong_password as exc:
                raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
            except _INVALID_FILE_METADATA + (TypeError,):
                return None
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise
                return None
            if not temporary.is_file() or not temporary.stat().st_size:
                return None
            with temporary.open("rb") as stream:
                return self.db.media_store.store_stream(stream, mime_type=mime, expected=expected)
        finally:
            temporary.unlink(missing_ok=True)


def _import_rows(
    db: VaultDB, cursor: sqlite3.Cursor, sessions: dict[int, dict[str, Any]], *, check_existing: bool,
    reuse_media: bool = False,
) -> Iterator[tuple[sqlite3.Row, dict[str, Any], str | None, tuple[str, bool, bool] | None, str | None]]:
    """Keep chronological order and bound prefetch by both row count and text length."""
    batch = []
    chars = 0

    def checked():
        known = db.existing_text_stanzas([key for row, _, _, key in batch if key and not row["local_path"]])
        attachments = db.existing_attachments([
            key for row, _, _, key in batch if key and row["local_path"]
        ]) if reuse_media else {}
        for row, session, stanza, key in batch:
            # Subsequent occurrences of the same stanza must see earlier inserts
            # and repairs in this batch, so always use the normal path for them.
            previous = known.pop(key, None)
            cached = attachments.pop(key, None)
            reusable = None
            if row["local_path"]:
                previous = None
            if row["local_path"] and cached:
                sha, rel, size, sender, reply, typed = cached
                try:
                    if valid_media_path(sha, rel) and size > 0:
                        path = db.media_store.resolve_rel_path(rel)
                        if path and path.stat().st_size == size:
                            reusable = sha
                            previous = (sender, reply, typed)
                except (OSError, ValueError):
                    pass
            yield row, session, stanza, previous, reusable

    for row in cursor:
        pk = row["ZCHATSESSION"]
        session = sessions.get(int(pk)) if pk is not None else None
        if session is None:
            continue
        stanza = str(row["ZSTANZAID"]).strip() if row["ZSTANZAID"] else None
        if not check_existing:
            yield row, session, stanza, None, None
            continue
        chat_id = session["chat_id"]
        key = (chat_id, stanza) if chat_id and stanza else None
        batch.append((row, session, stanza, key))
        chars += len(row["ZTEXT"] or "") + len(row["caption"] or "")
        if len(batch) >= 256 or chars >= 1024 * 1024:
            yield from checked()
            batch.clear()
            chars = 0
    if batch:
        yield from checked()


def import_chatstorage_sqlite(
    db: VaultDB,
    sqlite_path: Path,
    *,
    media_root: Optional[Path] = None,
    media_resolver: Optional[Callable[[str], Optional[Path]]] = None,
    media_bytes_resolver: Optional[Callable[[str], Optional[bytes]]] = None,
    _already_staged: bool = False,
    _whatsapp_text_only: bool = False,
    _selected_media: Optional[_SelectedMedia] = None,
    source: str = "ios_sqlite",
    extra_discarded_files: int = 0,
    record_run: bool = True,
    include_jids: Optional[Iterable[str]] = None,
    progress_callback: Optional[Callable[[int, int, int], None]] = None,
) -> ImportReport:
    """Import an iOS WhatsApp ChatStorage.sqlite into the unified VaultDB."""
    sqlite_path = Path(sqlite_path)
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"ChatStorage.sqlite not found: {sqlite_path}")
    if not _is_sqlite_file(sqlite_path):
        raise ValueError(
            "This ChatStorage.sqlite file appears to be encrypted or is not a valid SQLite database. "
            "For encrypted iPhone backups, select the backup folder containing Manifest.plist & Manifest.db "
            "and enter your iPhone Backup Password."
        )

    started = time.time()
    report = ImportReport(source=source, discarded_files=extra_discarded_files)

    with tempfile.TemporaryDirectory(prefix="wavault-ios-") as tmp:
        # Manifest imports already own a disposable copy, potentially several GB.
        working_db = sqlite_path if _already_staged else _copy_sqlite_with_wal(sqlite_path, Path(tmp))
        report.kept_bytes += working_db.stat().st_size
        conn = sqlite3.connect(str(working_db))
        conn.row_factory = sqlite3.Row
        try:
            chat_cols = _table_columns(conn, "ZWACHATSESSION")
            msg_cols = _table_columns(conn, "ZWAMESSAGE")
            media_cols = _table_columns(conn, "ZWAMEDIAITEM")
            if _whatsapp_text_only:
                # Keep the caption join but never select paths or attempt file resolution.
                media_cols.discard("ZMEDIALOCALPATH")
            member_cols = _table_columns(conn, "ZWAGROUPMEMBER")

            if not chat_cols or not msg_cols:
                raise ValueError(
                    "Invalid iOS WhatsApp database: missing ZWACHATSESSION or ZWAMESSAGE tables."
                )

            # 0. Build multi-source contact maps (ContactsV2, AddressBook, LIDAccount, PushName, 1:1 sessions)
            jid_names, phone_digits_names, lid_to_phone = _build_contact_maps(
                conn, sqlite_path, chat_cols, include_sidecars=not _whatsapp_text_only and _selected_media is None
            )

            @lru_cache(maxsize=4096)
            def _resolve_sender_from_maps(
                raw_jid: str,
                *,
                lid_hint: str = "",
                phone_hint: str = "",
            ) -> str:
                norm_j = normalize_jid(raw_jid) if raw_jid else ""
                if norm_j and norm_j in jid_names:
                    return jid_names[norm_j]

                cand_lid = _normalize_lid(lid_hint) or (norm_j if norm_j.endswith("@lid") else "")
                if cand_lid:
                    if cand_lid in jid_names:
                        return jid_names[cand_lid]
                    mapped = lid_to_phone.get(cand_lid, "")
                    if mapped:
                        if mapped in jid_names:
                            return jid_names[mapped]
                        hit = _lookup_phone_name(phone_digits_names, mapped)
                        if hit:
                            return hit

                if norm_j:
                    hit = _lookup_phone_name(phone_digits_names, norm_j)
                    if hit:
                        return hit
                if phone_hint:
                    hit = _lookup_phone_name(phone_digits_names, phone_hint)
                    if hit:
                        return hit
                return ""

            # 1. Load group members map: Z_PK -> (jid, display_name, lid_hint, phone_hint)
            # NEVER COALESCE ZCONTACTNAME & ZFIRSTNAME in SQL — iOS 26 puts base64 protobuf ("IAA=") in ZCONTACTNAME!
            members: dict[int, tuple[str, str, str, str]] = {}
            if member_cols:
                m_want = (
                    "ZMEMBERJID",
                    "ZCONTACTNAME",
                    "ZFIRSTNAME",
                    "ZLASTNAME",
                    "ZLID",
                    "ZPHONENUMBER",
                    "ZPARTNERNAME",
                )
                m_sel = ["Z_PK"] + [c if c in member_cols else f"NULL AS {c}" for c in m_want]
                member_rows = conn.execute(
                    f"SELECT {', '.join(m_sel)} FROM ZWAGROUPMEMBER"
                ).fetchall()
                # Pass 1a: harvest any LID <-> phone pairs from ZWAGROUPMEMBER
                for row in member_rows:
                    r_jid = str(row["ZMEMBERJID"] or "").strip()
                    r_lid = _normalize_lid(row["ZLID"])
                    r_phone = str(row["ZPHONENUMBER"] or "").strip()
                    norm_rj = normalize_jid(r_jid) if r_jid else ""
                    if not r_lid and norm_rj.endswith("@lid"):
                        r_lid = norm_rj
                    if r_lid:
                        if norm_rj and not norm_rj.endswith("@lid") and not norm_rj.endswith("@g.us"):
                            lid_to_phone.setdefault(r_lid, norm_rj)
                        elif r_phone:
                            d = _digits_only(r_phone)
                            if len(d) >= 7:
                                lid_to_phone.setdefault(r_lid, f"{d}@s.whatsapp.net")
                # Pass 1b: resolve clean display name per member in priority order
                for row in member_rows:
                    m_jid = str(row["ZMEMBERJID"] or "").strip()
                    m_lid = _normalize_lid(row["ZLID"]) or (
                        normalize_jid(m_jid) if m_jid and normalize_jid(m_jid).endswith("@lid") else ""
                    )
                    m_phone = str(row["ZPHONENUMBER"] or "").strip()
                    m_name = (
                        _clean_human_name(row["ZCONTACTNAME"])
                        or _combine_name(row["ZFIRSTNAME"], row["ZLASTNAME"])
                        or _clean_human_name(row["ZPARTNERNAME"])
                        or _resolve_sender_from_maps(m_jid, lid_hint=m_lid, phone_hint=m_phone)
                    )
                    members[int(row["Z_PK"])] = (m_jid, m_name, m_lid, m_phone)

            # 2. Resolve the chat selection before reading message bodies or media.
            allowed_jids: Optional[set[str]] = None
            if include_jids is not None:
                allowed_jids = {normalize_jid(j) for j in include_jids if str(j or "").strip()}
            excluded_chats = 0

            sessions: dict[int, dict[str, Any]] = {}
            chat_ids: set[int] = set()
            repeated_ids: set[int] = set()
            s_cols = ["Z_PK"]
            for col in ("ZCONTACTJID", "ZPARTNERNAME", "ZSESSIONTYPE", "ZARCHIVED"):
                s_cols.append(col if col in chat_cols else f"NULL AS {col}")
            with db.bulk_write():
                for row in conn.execute(f"SELECT {', '.join(s_cols)} FROM ZWACHATSESSION"):
                    pk = int(row["Z_PK"])
                    raw_jid = row["ZCONTACTJID"] or f"chat-{pk}@s.whatsapp.net"
                    norm = normalize_jid(raw_jid)
                    if allowed_jids is not None and norm not in allowed_jids:
                        excluded_chats += 1
                        continue
                    is_group = norm.endswith("@g.us") or (row["ZSESSIONTYPE"] == 1)
                    title = (row["ZPARTNERNAME"] or "").strip() or norm.split("@", 1)[0]
                    chat_id = db.upsert_chat(norm, title=title, is_group=is_group)
                    if chat_id in chat_ids:
                        repeated_ids.add(chat_id)
                    chat_ids.add(chat_id)
                    sessions[pk] = {"jid": norm, "title": title, "is_group": is_group, "chat_id": chat_id}
                    report.chats_processed += 1
            # Two sessions can normalize to one JID. Preserve chronological
            # metadata updates in that case, including conflicting group flags.
            if repeated_ids:
                for session in sessions.values():
                    if session["chat_id"] in repeated_ids:
                        session["chat_id"] = None

            # 3. Filter in the staged database, before sorting or fetching message bodies.
            # The temporary key set also works for selections above SQLite's variable limit.
            scope = ""
            if allowed_jids is not None:
                conn.execute("CREATE TEMP TABLE selected_chats (id INTEGER PRIMARY KEY)")
                conn.executemany("INSERT INTO selected_chats VALUES (?)", ((pk,) for pk in sessions))
                scope = "WHERE m.ZCHATSESSION IN (SELECT id FROM temp.selected_chats)"
            total_msgs = 0
            if progress_callback:
                total_msgs = conn.execute(f"SELECT COUNT(*) FROM ZWAMESSAGE m {scope}").fetchone()[0]
            cursor = _message_cursor(conn, msg_cols, media_cols, scope)
            fallback: Optional[dict[str, Optional[Path]]] = {} if allowed_jids is None else None
            unresolved_media = 0
            processed_msgs = 0
            seen_media_shas_this_run: set[str] = set()

            last_progress = time.monotonic()

            def processed(inserted: bool) -> None:
                nonlocal processed_msgs, last_progress
                if inserted:
                    report.messages_added += 1
                else:
                    report.messages_skipped += 1
                processed_msgs += 1
                if progress_callback and (processed_msgs % 1000 == 0 or processed_msgs == total_msgs
                                          or time.monotonic() - last_progress >= 1):
                    last_progress = time.monotonic()
                    try:
                        progress_callback(processed_msgs, total_msgs, report.media_added)
                    except Exception:
                        pass

            check_existing = "ZSTANZAID" in msg_cols and db.has_messages()
            with db.bulk_write():
              for row, sess, ext_id, existing, cached_sha in _import_rows(
                  db, cursor, sessions, check_existing=check_existing,
                  reuse_media=(media_bytes_resolver is not None or media_resolver is not None)
                              and _selected_media is None and not _whatsapp_text_only,
              ):
                from_me = bool(row["ZISFROMME"])

                # Resolve sender
                sender_jid = ""
                sender_name = "You" if from_me else sess["title"]
                if not from_me:
                    if row["ZGROUPMEMBER"] is not None and int(row["ZGROUPMEMBER"]) in members:
                        m_jid, m_name, m_lid, m_phone = members[int(row["ZGROUPMEMBER"])]
                        sender_jid = m_jid or m_lid or (row["ZFROMJID"] or "")
                        resolved = (
                            m_name
                            or _resolve_sender_from_maps(sender_jid, lid_hint=m_lid, phone_hint=m_phone)
                            or _clean_human_name(row["ZPUSHNAME"])
                        )
                        if not resolved:
                            fallback_id = ""
                            if m_lid and m_lid in lid_to_phone:
                                fallback_id = lid_to_phone[m_lid].split("@", 1)[0]
                            elif m_phone and not is_garbled_base64_name(m_phone):
                                fallback_id = m_phone
                            elif sender_jid:
                                fallback_id = sender_jid.split("@", 1)[0]
                                if sender_jid.endswith("@lid") and fallback_id.isdigit():
                                    fallback_id = f"Member …{fallback_id[-5:]}"
                            resolved = fallback_id or sess["title"]
                        sender_name = resolved
                    else:
                        sender_jid = row["ZFROMJID"] or sess["jid"]
                        resolved = _resolve_sender_from_maps(sender_jid) or _clean_human_name(row["ZPUSHNAME"])
                        if resolved:
                            sender_name = resolved

                # Parent and attachment metadata are joined only for the current message.
                reply_ext_id = row["parent_stanza"]
                reply_preview = row["parent_text"] or ""
                # A newer reader can recover an event subtype missing in older vaults.
                raw_type = row["ZMESSAGETYPE"]
                event = row["ZGROUPEVENTTYPE"] if raw_type == 6 else None
                if cached_sha and cached_sha not in seen_media_shas_this_run:
                    seen_media_shas_this_run.add(cached_sha)
                    report.media_deduped += 1
                if existing is not None and event is None:
                    old_name, has_reply, has_type = existing
                    if (has_type or type(raw_type) is not int) and (has_reply or not reply_preview) and not _needs_sender_name_repair(
                        old_name, sender_name, chat_title=sess["title"], is_group=sess["is_group"],
                    ):
                        processed(False)
                        continue
                ts = apple_ts_to_unix(row["ZMESSAGEDATE"])
                msg_type = IOS_MESSAGE_TYPE_MAP.get(int(raw_type) if raw_type is not None else 0, "text")
                body = (row["ZTEXT"] or "").strip()
                media_sha: Optional[str] = None
                media_caption = (row["caption"] or "").strip()
                local_rel = (row["local_path"] or "").strip()
                if cached_sha:
                    # insert_message still repairs missing replies and sender names.
                    media_sha = cached_sha
                elif local_rel:
                    stored = None
                    if _selected_media is not None:
                        if local_rel not in _selected_media.mapping:
                            report.media_omitted += 1
                        else:
                            stored = _selected_media.resolve(sess["jid"], local_rel)
                            if stored is None:
                                report.media_unavailable += 1
                    else:
                        orig_name = Path(local_rel).name
                        mime = guess_mime(orig_name)
                        if media_bytes_resolver is not None:
                            raw_bytes = media_bytes_resolver(local_rel)
                            if raw_bytes is not None:
                                stored = db.media_store.store_bytes(
                                    raw_bytes, original_name=orig_name, mime_type=mime
                                )
                        if stored is None:
                            resolved_file: Optional[Path] = None
                            if media_resolver is not None:
                                resolved_file = media_resolver(local_rel)
                            if resolved_file is None and media_root is not None:
                                resolved_file = _safe_media_lookup(media_root, local_rel, fallback=fallback)
                            if resolved_file and resolved_file.is_file():
                                orig_name = orig_name or resolved_file.name
                                mime = guess_mime(orig_name)
                                stored = db.media_store.store_file(
                                    resolved_file, original_name=orig_name, mime_type=mime
                                )
                        if stored is None:
                            unresolved_media += 1
                    if stored is not None:
                        newly_registered = db.register_media(stored)
                        media_sha = stored.sha256
                        if newly_registered and not stored.existed:
                            report.media_added += 1
                            report.kept_bytes += stored.size_bytes
                        elif stored.sha256 not in seen_media_shas_this_run:
                            report.media_deduped += 1
                        seen_media_shas_this_run.add(stored.sha256)
                        if msg_type == "text":
                            msg_type = classify_media_kind(stored.mime_type, stored.original_name)

                # If body is empty and media_caption exists, keep caption accessible
                if not body and media_caption:
                    body = media_caption
                    media_caption = ""

                res = db.insert_message(
                    chat_jid=sess["jid"],
                    _prepared_chat_id=sess["chat_id"],
                    chat_title=sess["title"],
                    is_group=sess["is_group"],
                    external_id=ext_id,
                    sender_jid=sender_jid,
                    sender_name=sender_name,
                    from_me=from_me,
                    timestamp=ts,
                    body=body,
                    message_type=msg_type,
                    ios_group_event=event if type(event) is int else None,
                    ios_message_type=raw_type if type(raw_type) is int else None,
                    reply_to_external_id=reply_ext_id,
                    reply_preview=reply_preview,
                    media_sha256=media_sha,
                    media_caption=media_caption,
                    source=source,
                    refresh_chat_stats=False,
                )
                processed(res.inserted)
        finally:
            conn.close()

    db.refresh_imported_chat_stats(chat_ids)
    excl_note = f" ({excluded_chats} unselected chat(s) excluded)" if excluded_chats else ""
    report.detail = (
        f"Imported {report.messages_added} new messages ({report.messages_skipped} already in vault), "
        f"{report.media_added} new media files ({report.media_deduped} deduplicated){excl_note}."
    )
    if _whatsapp_text_only:
        report.detail += " Text-only import skipped attachment files and external contacts."
    elif _selected_media is not None:
        report.detail += (
            f" {report.media_omitted} attachment reference(s) omitted by selection,"
            f" {report.media_unavailable} requested attachment reference(s) unavailable."
        )
    elif unresolved_media:
        report.media_unavailable = unresolved_media
        report.detail += f" {unresolved_media} attachment reference(s) could not be resolved safely."
    if record_run:
        db.record_sync_run(
            source=source,
            status="completed",
            started_at=started,
            finished_at=time.time(),
            messages_added=report.messages_added,
            messages_skipped=report.messages_skipped,
            media_added=report.media_added,
            media_deduped=report.media_deduped,
            kept_bytes=report.kept_bytes,
            discarded_files=report.discarded_files,
            detail=report.detail,
        )
    return report


def _locate_itunes_file(backup_dir: Path, file_id: str) -> Optional[Path]:
    """Locate a hashed backup file inside an iTunes / Apple Devices backup directory."""
    if not file_id or "/" in file_id or "\\" in file_id or ".." in file_id:
        return None
    # Modern iOS 10+ layout: <backup>/<fileID[:2]>/<fileID>
    nested = backup_dir / file_id[:2] / file_id
    if nested.is_file():
        return nested
    flat = backup_dir / file_id
    if flat.is_file():
        return flat
    return None


def _selected_manifest(
    stack: ExitStack, folder: Path, tmp_dir: Path, password: str | None,
    *, immutable: bool = False,
) -> tuple[Path, sqlite3.Connection, tuple[Any, type[Exception]] | None]:
    """Open one selected backup using only its own credentials and temporary manifest."""
    manifest_path = folder / "Manifest.db"
    if not _safe_backup_entry(manifest_path):
        raise FileNotFoundError("Selected media requires an Apple backup with Manifest.db.")
    for name in ("Manifest.plist", "Manifest.db-wal", "Manifest.db-shm", "Manifest.db-journal"):
        _safe_backup_entry(folder / name)
    if immutable:
        _require_stable_manifest(manifest_path)
    decryptor = None
    if is_ios_backup_encrypted(folder):
        decryptor = stack.enter_context(_open_encrypted_backup(folder, password))
        manifest_path = tmp_dir / "Manifest.db"
        decryptor[0].save_manifest_file(str(manifest_path))
    if immutable and decryptor:
        _require_stable_manifest(manifest_path)
    uri = manifest_path.resolve().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    manifest = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
    return manifest_path, manifest, decryptor


def import_itunes_backup_folder(
    db: VaultDB,
    backup_dir: Path,
    *,
    source: str = "itunes_backup",
    include_jids: Optional[Iterable[str]] = None,
    backup_password: Optional[str] = None,
    whatsapp_text_only: bool = False,
    selected_media: dict[str, str] | None = None,
    originals_dir: Path | None = None,
    originals_password: str | None = None,
    original_checks: dict[str, tuple[int, bytes]] | None = None,
    progress_callback: Optional[Callable[[int, int, int], None]] = None,
) -> ImportReport:
    """Import WhatsApp from an existing iTunes/Apple Devices backup folder.

    With whatsapp_text_only, stage only ChatStorage and its committed WAL. The
    default also looks up attachments and contact databases for sender names.
    With selected_media, import only the specified chats and their authorized
    local path -> Apple fileID pairs, without any external contacts.
    When originals_dir is provided, read messages exclusively from backup_dir
    and source only verified attachments from the second backup.
    Supports both unencrypted and Apple-encrypted backups (decrypting strictly in a
    temporary directory / RAM and wiping all decrypted temporary files on exit).
    """
    backup_dir = Path(backup_dir).resolve()
    manifest_path = backup_dir / "Manifest.db"
    if originals_dir is not None or originals_password is not None or original_checks is not None:
        if (selected_media is None or not isinstance(originals_dir, (str, Path))
                or not str(originals_dir).strip() or not isinstance(original_checks, dict)
                or (originals_password is not None and not isinstance(originals_password, str))):
            raise ValueError("Choose a second Apple backup and review the attachment selection.")
        originals_dir = Path(originals_dir).absolute()
        if (originals_dir == backup_dir or originals_dir.resolve() != originals_dir
                or not _safe_backup_entry(originals_dir, directory=True)):
            raise ValueError("Choose a different local Apple backup for attachment originals.")
        original_checks = dict(original_checks)
    if selected_media is not None:
        if whatsapp_text_only or not isinstance(selected_media, dict):
            raise ValueError("Selected media requires an attachment plan and cannot be used with text-only import.")
        if include_jids is None or isinstance(include_jids, (str, bytes)):
            raise ValueError("Select at least one chat before importing selected media.")
        include_jids = tuple(include_jids)
        if not include_jids or not all(isinstance(j, str) and j.strip() for j in include_jids):
            raise ValueError("Select at least one chat before importing selected media.")
        with ExitStack() as stack:
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="wavault-selected-")))
            dual_source = originals_dir is not None
            manifest_path, manifest, decryptor = _selected_manifest(
                stack, backup_dir, tmp_dir, backup_password, immutable=dual_source,
            )
            staged = stage_selected_chatstorage(manifest_path, backup_dir, tmp_dir, decryptor, immutable=dual_source)
            primary = None
            if originals_dir is not None:
                primary = manifest
                originals_tmp = tmp_dir / "originals"
                originals_tmp.mkdir()
                _, manifest, decryptor = _selected_manifest(
                    stack, originals_dir, originals_tmp, originals_password, immutable=True,
                )
            resolver = _SelectedMedia(
                db, manifest, originals_dir or backup_dir, tmp_dir, dict(selected_media), decryptor,
                primary_manifest=primary, original_checks=original_checks,
            )
            return import_chatstorage_sqlite(
                db, staged, _already_staged=True, source=source, include_jids=include_jids,
                _selected_media=resolver,
                progress_callback=progress_callback,
            )

    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"Manifest.db not found in {backup_dir}. Select an iTunes/Apple Devices backup folder."
        )

    encrypted = is_ios_backup_encrypted(backup_dir)
    if whatsapp_text_only:
        with tempfile.TemporaryDirectory(prefix="wavault-text-") as tmp:
            staged = _stage_messages_only(
                backup_dir, Path(tmp), encrypted=encrypted, backup_password=backup_password
            )
            return import_chatstorage_sqlite(
                db,
                staged,
                _already_staged=True,
                _whatsapp_text_only=True,
                source=source,
                include_jids=include_jids,
                progress_callback=progress_callback,
            )

    if encrypted:
        with tempfile.TemporaryDirectory(prefix="wavault-enc-itunes-") as tmp:
            tmp_dir = Path(tmp)
            with _open_encrypted_backup(backup_dir, backup_password) as (eb, wrong_pw_exc):
                tmp_manifest = tmp_dir / "Manifest.db"
                try:
                    eb.save_manifest_file(str(tmp_manifest))
                except wrong_pw_exc as exc:
                    raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc

                total_files, rows = _query_manifest_whatsapp_rows(tmp_manifest, include_file_blob=True)
                non_wa_skipped = max(0, total_files - len(rows))
                staged_db, encrypted_media = _extract_encrypted_chatstorage_set(
                    eb, wrong_pw_exc, rows, tmp_dir, backup_dir=backup_dir
                )

                del rows
                media_tmp_dir = tmp_dir / "media_extract"
                media_tmp_dir.mkdir(exist_ok=True)
                missing_media_keys: set[str] = set()

                # Unlock keybag once up-front if supported so per-file direct decryption skips all SQLite table scans (300x faster!)
                has_fast_decrypt = hasattr(eb, "_decrypt_inner_file")

                def resolve_encrypted_media_bytes(local_rel: str) -> Optional[bytes]:
                    meta = encrypted_media.lookup(local_rel, selected=include_jids is not None)
                    if not meta:
                        return None
                    raw_rel, domain, fid, file_bplist = meta
                    cache_key = f"{domain}:{raw_rel}"
                    if cache_key in missing_media_keys:
                        return None

                    # 300x Fast Path: decrypt directly using pre-loaded (fileID, file_bplist) — ZERO Manifest.db scans!
                    if has_fast_decrypt and fid and file_bplist:
                        if _locate_itunes_file(backup_dir, fid) is None:
                            missing_media_keys.add(cache_key)
                            return None
                        try:
                            data = eb._decrypt_inner_file(file_id=fid, file_bplist=file_bplist)
                            if isinstance(data, (bytes, bytearray)):
                                return bytes(data)
                        except wrong_pw_exc as exc:
                            raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
                        except (FileNotFoundError, ValueError, OSError):
                            missing_media_keys.add(cache_key)
                            return None
                        except MemoryError:
                            pass
                        except Exception:
                            # Fall through to public API if internal signature ever changes
                            pass

                    if hasattr(eb, "extract_file_as_bytes"):
                        try:
                            data = eb.extract_file_as_bytes(relative_path=raw_rel, domain_like=domain)
                            if isinstance(data, (bytes, bytearray)):
                                return bytes(data)
                        except wrong_pw_exc as exc:
                            raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
                        except (FileNotFoundError, ValueError, OSError):
                            missing_media_keys.add(cache_key)
                            return None
                        except MemoryError:
                            # Fall back to chunked file extraction below for very large videos
                            pass

                    # Fallback: chunked extract_file into tmpdir then immediately delete
                    tmp_out = media_tmp_dir / f"item_{abs(hash(cache_key))}.bin"
                    try:
                        eb.extract_file(
                            relative_path=raw_rel,
                            domain_like=domain,
                            output_filename=str(tmp_out),
                        )
                        if tmp_out.is_file():
                            return tmp_out.read_bytes()
                    except wrong_pw_exc as exc:
                        raise ValueError(INCORRECT_PASSPHRASE_MSG) from exc
                    except (FileNotFoundError, ValueError, OSError):
                        missing_media_keys.add(cache_key)
                    finally:
                        try:
                            if tmp_out.exists():
                                tmp_out.unlink()
                        except OSError:
                            pass
                    return None

                return import_chatstorage_sqlite(
                    db,
                    staged_db,
                    _already_staged=True,
                    media_bytes_resolver=resolve_encrypted_media_bytes,
                    source=source,
                    extra_discarded_files=non_wa_skipped,
                    record_run=True,
                    include_jids=include_jids,
                    progress_callback=progress_callback,
                )

    # Unencrypted iTunes/Apple Devices backup folder
    total_files, rows = _query_manifest_whatsapp_rows(manifest_path)
    wa_count = len(rows)
    non_wa_skipped = max(0, total_files - wa_count)

    # Index WhatsApp relativePath -> on-disk hashed file path (+ contact/LID sidecars)
    media_index = _ManifestMedia[Path]()
    sidecar_srcs: dict[str, Path] = {}
    for row in rows:
        path = _manifest_path(row)
        name = path.rsplit("/", 1)[-1]
        if name in _CHAT_FILES:
            continue
        fpath = _locate_itunes_file(backup_dir, row["fileID"])
        if not fpath:
            continue
        domain = row["domain"]
        out_name = _CONTACT_FILES.get(name)
        if out_name:
            if out_name not in sidecar_srcs or "shared" in domain.lower():
                sidecar_srcs[out_name] = fpath
        elif domain in WHATSAPP_IOS_DOMAINS:
            media_index.add(path, fpath)

    def resolve_from_manifest(local_rel: str) -> Optional[Path]:
        return media_index.lookup(local_rel, selected=include_jids is not None)

    # Assemble the selected database and optional contacts in a private directory.
    with tempfile.TemporaryDirectory(prefix="wavault-itunes-") as tmp:
        tmp_path = Path(tmp)
        staged_db = _stage_chatstorage(rows, backup_dir, tmp_path)
        del rows
        for out_name, src_file in sidecar_srcs.items():
            try:
                shutil.copy2(src_file, tmp_path / out_name)
            except OSError:
                pass

        return import_chatstorage_sqlite(
            db,
            staged_db,
            _already_staged=True,
            media_resolver=resolve_from_manifest,
            source=source,
            extra_discarded_files=non_wa_skipped,
            record_run=True,
            include_jids=include_jids,
            progress_callback=progress_callback,
        )


import_ios_chatstorage = import_chatstorage_sqlite
