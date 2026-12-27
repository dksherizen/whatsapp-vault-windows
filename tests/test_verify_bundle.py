"""Portable ZIP checks use local synthetic exports and never touch a user vault."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from whatsapp_vault.db import VaultDB
from whatsapp_vault.exporter import export_zip_bundle
from whatsapp_vault.verify_bundle import VerificationError, main, verify_bundle


@pytest.fixture
def vault(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        img = db.media_store.store_bytes(b"IMAGE-CONTENT", "test.png")
        db.register_media(img)
        db.insert_message(chat_jid="12@g.us", timestamp=123, body='Private "text"\nNew line', media_sha256=img.sha256)
        db.insert_message(chat_jid="34@g.us", timestamp=456, body="Another private chat")
        db.register_media(db.media_store.store_bytes(b"registered but unused", "other.bin"))
        yield db


def _contents(vault, tmp_path, **kwargs):
    with zipfile.ZipFile(export_zip_bundle(vault, tmp_path / "original.zip", **kwargs)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _repack(tmp_path, contents):
    dest = tmp_path / "repacked.zip"
    with zipfile.ZipFile(dest, "w") as zf:
        for name, data in contents.items():
            zf.writestr(name, data)
    return dest


@pytest.mark.parametrize(("chat_id", "ai"), [(None, True), (None, False), (1, True), (2, False)])
def test_cli_checks_entire_zip_without_changing_files(vault, tmp_path, chat_id, ai):
    path = export_zip_bundle(vault, tmp_path / "backup file.zip", chat_id=chat_id, include_ai_archive=ai)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    cmd = [sys.executable, "-m", "whatsapp_vault.verify_bundle", str(path)]
    run = subprocess.run(cmd, check=False, capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1])
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stderr == ""
    assert ("Full archive" if chat_id is None else "Single chat") in run.stdout
    assert ("messages 2" if chat_id is None else "messages 1") in run.stdout
    assert "private" not in run.stdout.lower()
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_empty_archive_is_valid(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        path = export_zip_bundle(db, tmp_path / "empty.zip")
        assert verify_bundle(path)["messages_count"] == 0


@pytest.mark.parametrize("case", [
    "no-csv", "no-month", "no-media", "no-db", "empty-viewer", "wrong-count", "bad-db",
    "wrong-sha", "bad-json", "bad-path", "extra-media", "extra-db", "extra-ai", "wrong-chat", "wrong-csv", "bad-link",
])
def test_detects_inconsistencies_even_with_fresh_zip_crcs(vault, tmp_path, case):
    scoped = case in {"extra-db", "extra-ai", "wrong-chat"}
    contents = _contents(vault, tmp_path, chat_id=1 if scoped else None)
    media = next(k for k, v in contents.items() if v == b"IMAGE-CONTENT")
    if case == "no-csv":
        del contents["archive.csv"]
    elif case == "no-month":
        del contents[next(k for k in contents if k.startswith("ai-archive/by-chat/"))]
    elif case == "no-media":
        del contents[media]
    elif case == "no-db":
        del contents["vault.db"]
    elif case == "empty-viewer":
        contents["index.html"] = b""
    elif case == "wrong-count":
        doc = json.loads(contents["manifest.json"])
        doc["messages_count"] += 1
        contents["manifest.json"] = json.dumps(doc)
    elif case == "bad-db":
        contents["vault.db"] = b"not SQLite"
    elif case == "wrong-sha":
        contents[media] = b"X" * len(contents[media])
    elif case == "bad-json":
        contents["archive.json"] = b"{}"
    elif case == "bad-path":
        contents["ai-archive/../../escape"] = b"unsafe"
    elif case == "extra-media":
        contents["media/unrelated"] = b"unexpected"
    elif case == "extra-db":
        contents["vault.db"] = b"unrelated"
    elif case == "extra-ai":
        contents["ai-archive/index.json"] = b"{}"
    elif case == "wrong-csv":
        contents["archive.csv"] = contents["archive.csv"].replace(b"Private", b"Changed")
    elif case == "bad-link":
        doc = json.loads(contents["archive.json"])
        doc["media"][0]["rel_path"] = doc["media"][0]["rel_path"].removeprefix("media/")
        contents["archive.json"] = json.dumps(doc)
    elif case == "wrong-chat":
        doc = json.loads(contents["archive.json"])
        doc["chats"][0]["id"] += 1
        contents["archive.json"] = json.dumps(doc)
    with pytest.raises(VerificationError):
        verify_bundle(_repack(tmp_path, contents))
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("sql", [
    "UPDATE media SET size_bytes=0",
    "UPDATE messages SET body='Edited'",
    "DROP TABLE messages_fts",
])
def test_inconsistent_but_readable_database_fails(vault, tmp_path, sql):
    contents = _contents(vault, tmp_path)
    altered = tmp_path / "other.db"
    altered.write_bytes(contents["vault.db"])
    with closing(sqlite3.connect(str(altered))) as db:
        db.execute(sql)
        db.commit()
    contents["vault.db"] = altered.read_bytes()
    with pytest.raises(VerificationError):
        verify_bundle(_repack(tmp_path, contents))


def test_damaged_member_crc_duplicate_member_and_missing_path(vault, tmp_path, capsys):
    contents = _contents(vault, tmp_path)
    path = _repack(tmp_path, contents)
    path.write_bytes(path.read_bytes().replace(b"IMAGE-CONTENT", b"ALTER-CONTENT", 1))
    assert main([str(path)]) == 1
    output = capsys.readouterr().out
    assert "FAILED" in output and "Private" not in output
    path = _repack(tmp_path, contents)
    with zipfile.ZipFile(path, "a") as zf, pytest.warns(UserWarning, match="Duplicate"):
        zf.writestr("archive.csv", contents["archive.csv"])
    with pytest.raises(VerificationError, match="duplicate"):
        verify_bundle(path)
    assert main([str(tmp_path / "no-file")]) == 1
    with pytest.raises(SystemExit) as error:
        main([])
    assert error.value.code == 2
