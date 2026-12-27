"""Time the computer-side text import and archive refresh with a disposable iOS backup."""

import argparse
import plistlib
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from whatsapp_vault import __version__
from whatsapp_vault.ai_archive import build_ai_archive
from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import import_itunes_backup_folder

DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
CHAT_FILE = "7c7fba66680ef796b916b067077cc246adacf01d"
CHATS = tuple(f"team{i}@g.us" for i in range(25))


def _phone(root: Path) -> Path:
    folder = root / "phone"
    folder.mkdir()
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    with closing(sqlite3.connect(folder / "Manifest.db")) as manifest:
        manifest.execute("CREATE TABLE Files(fileID TEXT PRIMARY KEY, domain, relativePath, flags)")
        manifest.execute("INSERT INTO Files VALUES(?,?,?,1)", (CHAT_FILE, DOMAIN, "ChatStorage.sqlite"))
        manifest.commit()
    with closing(sqlite3.connect(folder / CHAT_FILE)) as chat:
        chat.executescript("""
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZTITLE TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL,
                ZSTANZAID TEXT, ZTEXT TEXT, ZMESSAGETYPE INTEGER, ZMEDIAITEM INTEGER);
        """)
        chat.executemany("INSERT INTO ZWACHATSESSION VALUES(?,?,?)",
                         ((i + 1, jid, f"Team {i}") for i, jid in enumerate(CHATS)))
        chat.commit()
    return folder


def benchmark(root: Path, count: int) -> None:
    source = _phone(root)
    print(f"Vault {__version__}, {count:,} synthetic texts in 25 chats. No device or USB transfer.")
    total = 0
    with closing(VaultDB(root / "vault.db")) as db:
        for label, added in (("First run", count), ("Unchanged", 0), ("20 more texts", 20)):
            if added:
                with closing(sqlite3.connect(source / CHAT_FILE)) as chat:
                    chat.executemany("INSERT INTO ZWAMESSAGE VALUES(?,?,?,?,?,0,NULL)", (
                        (i + 1, i % len(CHATS) + 1, 695779200 + i * 62700000 / count, f"ext{i}",
                         f"Synthetic item {i} about the schedule, reviewed in the morning. ☕️  第三天")
                        for i in range(total, total + added)
                    ))
                    chat.commit()
            total += added
            start = perf_counter()
            report = import_itunes_backup_folder(db, source, include_jids=CHATS, whatsapp_text_only=True)
            imported = perf_counter()
            archive = build_ai_archive(db, root / "ai-archive")
            finished = perf_counter()
            assert report.messages_added == added and report.messages_skipped == total - added
            assert archive.messages_indexed == total
            if not added:
                assert not archive.files_written and archive.messages_reused == total
            print(f"{label:14} import {imported-start:6.2f}s   archive {finished-imported:6.2f}s   "
                  f"total {finished-start:6.2f}s   {archive.months_reused}/{archive.months_total} months reused")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--messages", type=int, default=100000)
    args = parser.parse_args()
    if args.messages < 1:
        parser.error("--messages must be positive")
    with TemporaryDirectory(prefix="vault-benchmark-") as temp:
        benchmark(Path(temp), args.messages)
