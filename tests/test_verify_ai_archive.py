"""Repacked ZIPs can have clean CRCs but inconsistent or incomplete AI views."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import zipfile
from contextlib import closing

import pytest

from whatsapp_vault import ai_markdown
from whatsapp_vault.db import VaultDB
from whatsapp_vault.exporter import export_zip_bundle
from whatsapp_vault.verify_bundle import VerificationError, verify_bundle

INDEX = "ai-archive/index.json"
JAN = "ai-archive/by-month/2025/2025-01.csv"


@pytest.fixture
def files(tmp_path):
    with closing(VaultDB(tmp_path / "synthetic.db")) as db:
        db.upsert_chat("empty@g.us", "Empty")
        image = db.media_store.store_bytes(b"synthetic", original_name="image.jpg")
        db.register_media(image)
        db.upsert_media_enrichment(image.sha256, kind="image", status="completed", summary="Image description")
        db.insert_message(
            chat_jid="team@g.us", chat_title="+Team", sender_name="+Dana",
            timestamp=1735689599, external_id="parent", body="Prior month",
        )
        db.insert_message(
            chat_jid="team@g.us", sender_name="Sam", timestamp=1735689600, external_id="child",
            reply_to_external_id="parent", reply_preview="multi\nline preview",
            reactions=[{"emoji": "🎉", "sender": "Dana"}], body="First message",
        )
        db.insert_message(
            chat_jid="123", chat_title="חברים", from_me=True, timestamp=1735689600,
            message_type="image", media_caption="Image caption", media_sha256=image.sha256,
        )
        db.insert_message(chat_jid="team@g.us", timestamp=1735689601, body=" =1+1\nSecond line")
        path = export_zip_bundle(db, tmp_path / "source.zip")
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _write(tmp_path, files):
    path = tmp_path / "repacked.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def _rows(data):
    return list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))


def _csv(rows):
    text = io.StringIO(newline="")
    csv.writer(text).writerows(rows)
    return text.getvalue().encode("utf-8")


def _remove_markdown(files):
    doc = json.loads(files[INDEX])
    doc.pop("markdown_version")
    doc.pop("media_location")
    for chat in doc["chats"]:
        for key in ("markdown_index", "markdown_files", "media_index"):
            chat.pop(key)
    files[INDEX] = json.dumps(doc)
    for name in list(files):
        if name.startswith("ai-archive/Chats/") or name == "ai-archive/CLAUDE.md":
            del files[name]


@pytest.mark.parametrize("case", [
    "missing-guide", "missing-chat", "missing-empty-chat", "missing-media", "missing-month",
    "tampered-guide", "tampered-catalog", "tampered-chat", "tampered-month", "tampered-media", "extra-page",
    "swapped-months", "renamed-folder", "wrong-media-index", "missing-chat-key", "wrong-root",
    "unknown-version", "boolean-version", "missing-version", "missing-skills", "unsorted-catalog",
])
def test_markdown_members_and_contents_must_match_the_snapshot(files, tmp_path, case):
    doc = json.loads(files[INDEX])
    team = next(c for c in doc["chats"] if c["chat_name"] == "+Team")
    empty = next(c for c in doc["chats"] if not c["message_count"])
    with_image = next(c for c in doc["chats"] if c["media_count"])
    target = {
        "guide": "ai-archive/CLAUDE.md",
        "catalog": "ai-archive/INDEX.md",
        "chat": "ai-archive/" + team["markdown_index"],
        "empty-chat": "ai-archive/" + empty["markdown_index"],
        "month": "ai-archive/" + team["markdown_files"][-1],
        "media": "ai-archive/" + with_image["media_index"],
    }
    action, _, page = case.partition("-")
    if action == "missing" and page in target:
        del files[target[page]]
    elif action == "tampered":
        # Equal length and a fresh CRC. A presence/size check cannot detect this.
        data = files[target[page]]
        offset = len(data) // 2
        files[target[page]] = data[:offset] + bytes([data[offset] ^ 1]) + data[offset + 1:]
    elif case == "extra-page":
        files[f"ai-archive/Chats/{empty['slug']}/Media.md"] = files[target["media"]]
    elif case == "swapped-months":
        team["markdown_files"].reverse()
    elif case == "renamed-folder":
        # Moving the page and updating the index together still must fail.
        team["markdown_files"][-1] = "Chats/foreign/2025-01.md"
        files["ai-archive/Chats/foreign/2025-01.md"] = files.pop(target["month"])
    elif case == "wrong-media-index":
        empty["media_index"] = with_image["media_index"]
    elif case == "missing-chat-key":
        team.pop("markdown_index")
    elif case == "wrong-root":
        doc["media_location"] = "https://invalid.example"
    elif case == "unknown-version":
        doc["markdown_version"] = 2
    elif case == "boolean-version":
        doc["markdown_version"] = True
    elif case == "missing-version":
        del doc["markdown_version"]
    elif case == "missing-skills":
        files = {name: data for name, data in files.items() if not name.startswith("ai-archive/AI-SKILLS/")}
    elif case == "unsorted-catalog":
        doc["chats"].reverse()
        files[target["catalog"]] = ai_markdown.archive_index(doc)
        rows = _rows(files["ai-archive/chats_index.csv"])
        files["ai-archive/chats_index.csv"] = _csv([rows[0], *reversed(rows[1:])])
    files[INDEX] = json.dumps(doc)
    path = _write(tmp_path, files)
    with zipfile.ZipFile(path) as bundle:
        assert bundle.testzip() is None
    with pytest.raises(VerificationError) as error:
        verify_bundle(path)
    assert "+Team" not in str(error.value) and "Image description" not in str(error.value)


def test_legacy_enriched_archive_without_markdown_accepts_no_stray_references(files, tmp_path):
    _remove_markdown(files)
    assert verify_bundle(_write(tmp_path, files))["messages_count"] == 4
    doc = json.loads(files[INDEX])
    doc["chats"][0]["markdown_files"] = ["Chats/foreign/2025-01.md"]
    files[INDEX] = json.dumps(doc)
    with pytest.raises(VerificationError):
        verify_bundle(_write(tmp_path, files))


def test_markdown_checks_secondary_enrichment_not_present_in_csv(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        voice = db.media_store.store_bytes(b"voice", original_name="memo.opus")
        db.register_media(voice)
        db.upsert_media_enrichment(voice.sha256, kind="voice", transcript="Spoken text", summary="Short recap")
        for i, timestamp in enumerate([1735689599, 1735689600, 1735689610, 1735776000]):
            db.insert_message(chat_jid="demo@g.us", timestamp=timestamp, external_id=f"voice-{i}",
                              media_sha256=voice.sha256, message_type="audio", body=f"Message {i}")
        path = export_zip_bundle(db, tmp_path / "multi.zip")
    assert verify_bundle(path)["messages_count"] == 4
    with zipfile.ZipFile(path) as bundle:
        contents = {name: bundle.read(name) for name in bundle.namelist()}
    assert b"Spoken text" in contents[JAN] and b"Short recap" not in contents[JAN]
    snap = tmp_path / "other.db"
    snap.write_bytes(contents["vault.db"])
    with closing(sqlite3.connect(snap)) as conn:
        conn.execute("UPDATE media_enrichments SET summary='Other recap'")
        conn.commit()
    contents["vault.db"] = snap.read_bytes()
    with pytest.raises(VerificationError, match="Markdown"):
        verify_bundle(_write(tmp_path, contents))


@pytest.mark.parametrize("case", [
    "no-month-data", "changed-chat", "both-views", "enrichment", "reply", "index-header", "month-index",
    "month-count", "chat-count", "month-path", "chat-path", "chat-duplicate", "order", "wrong-month",
    "wrong-participant", "wrong-media-total", "wrong-date-span", "extra-row", "wrong-scope",
])
def test_inconsistent_ai_archive_fails_even_after_repacking(files, tmp_path, case):
    doc = json.loads(files[INDEX])
    team = next(c for c in doc["chats"] if c["chat_name"] == "+Team")
    chat_csv = "ai-archive/" + team["monthly_files"][-1]
    if case == "no-month-data":
        files[JAN] = b"NO_DATA"
    elif case == "changed-chat":
        files[chat_csv] = files[chat_csv].replace(b"First message", b"Altered")
    elif case in {"both-views", "enrichment", "reply"}:
        old = {"both-views": b"First message", "enrichment": b"Image description", "reply": b"+Dana"}[case]
        for name in files:
            if name.startswith("ai-archive/by-") and name.endswith("2025-01.csv"):
                files[name] = files[name].replace(old, b"Altered")
    elif case == "index-header":
        files["ai-archive/chats_index.csv"] = b"wrong,header\r\n"
    elif case == "month-index":
        files["ai-archive/months_index.csv"] += b'unclosed,"quote'
    elif case == "month-count":
        doc["months"][-1]["message_count"] += 1
    elif case == "chat-count":
        team["message_count"] += 1
    elif case == "month-path":
        doc["months"][-1]["file_path"] = "by-month/2024/2025-01.csv"
        files["ai-archive/by-month/2024/2025-01.csv"] = files.pop(JAN)
    elif case == "chat-path":
        team["monthly_files"][-1] = "by-chat/other/2025-01.csv"
        files["ai-archive/by-chat/other/2025-01.csv"] = files.pop(chat_csv)
    elif case == "chat-duplicate":
        doc["chats"].append(team)
    elif case == "order":
        rows = _rows(files[JAN])
        rows[1], rows[2] = rows[2], rows[1]  # Tied timestamps still have a deterministic ID order.
        files[JAN] = _csv(rows)
    elif case == "wrong-month":
        doc["months"].reverse()
    elif case == "wrong-participant":
        team["participants"] = []
    elif case == "wrong-media-total":
        doc["totals"]["media_references"] += 1
    elif case == "wrong-date-span":
        doc["date_span"]["first_message_iso"] = ""
    elif case == "extra-row":
        files[chat_csv] += _csv([_rows(files[chat_csv])[-1]])
    elif case == "wrong-scope":
        doc["sync_scope"] = "selected"
    files[INDEX] = json.dumps(doc)
    path = _write(tmp_path, files)
    with zipfile.ZipFile(path) as bundle:
        assert bundle.testzip() is None
    with pytest.raises(VerificationError) as error:
        verify_bundle(path)
    assert "+Dana" not in str(error.value) and "First message" not in str(error.value)


@pytest.mark.parametrize("legacy", [False, True])
def test_valid_ai_views_with_reply_enrichment_caption_and_formula_values(files, tmp_path, legacy):
    if legacy:
        archive = json.loads(files["archive.json"])
        for chat in archive["chats"]:
            for msg in chat["messages"]:
                msg.pop("media_caption")
        files["archive.json"] = json.dumps(archive)
        for name in files:
            if name.endswith(".csv"):
                files[name] = files[name].replace(b"'+", b"+").replace(b"' =", b" =")
    assert verify_bundle(_write(tmp_path, files))["messages_count"] == 4


def test_pre_media_reader_archive_without_enrichment_column(files, tmp_path):
    _remove_markdown(files)
    snapshot = tmp_path / "old.db"
    snapshot.write_bytes(files["vault.db"])
    with closing(sqlite3.connect(snapshot)) as conn:
        conn.execute("DROP TABLE media_enrichments")
        conn.commit()
    files["vault.db"] = snapshot.read_bytes()
    doc = json.loads(files[INDEX])
    index = doc["columns"].index("media_ai_text")
    doc["columns"].pop(index)
    doc["totals"].pop("media_enriched")
    doc["totals"].pop("media_enrichments_by_kind")
    doc.pop("sync_scope")
    files[INDEX] = json.dumps(doc)
    for name in list(files):
        if name.startswith("ai-archive/AI-SKILLS/"):
            del files[name]
        elif name.startswith("ai-archive/by-"):
            rows = _rows(files[name])
            for row in rows:
                row.pop(index)
            files[name] = _csv(rows)
    assert verify_bundle(_write(tmp_path, files))["messages_count"] == 4


def test_streams_long_csv_fields_and_restores_limit(tmp_path, monkeypatch):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        db.insert_message(chat_jid="1", timestamp=100, body="=value\n" + "text,\n" * 50000)
        path = export_zip_bundle(db, tmp_path / "long.zip")

    original = zipfile.ZipExtFile.read

    def read(source, n=-1):
        if source.name.endswith((".csv", ".md")):
            assert n >= 0, "CSV and Markdown data must be streamed"
        if source.name.endswith(".md"):
            assert n <= 256 * 1024, "Read one bounded Markdown chunk at a time"
        return original(source, n)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", read)
    limit = csv.field_size_limit()
    assert verify_bundle(path)["messages_count"] == 1
    assert csv.field_size_limit() == limit


@pytest.mark.parametrize("field", [
    "chat_title", "sender_name", "reply_preview", "message_type", "media_filename",
    "media_caption", "from_me", "reactions", "source",
])
def test_root_csv_fields_must_match_json_even_with_fresh_crcs(files, tmp_path, field):
    rows = _rows(files["archive.csv"])
    column = rows[0].index(field)
    target = next((row for row in rows[1:] if row[column]), rows[1])
    target[column] = "Changed"
    files["archive.csv"] = _csv(rows)
    with pytest.raises(VerificationError):
        verify_bundle(_write(tmp_path, files))


@pytest.mark.parametrize("statement", [
    "UPDATE chats SET message_count=999", "UPDATE chats SET title='Altered'",
    "UPDATE messages SET sender_name='Altered'", "UPDATE messages SET media_caption='Altered'",
    "UPDATE messages SET external_id='Changed' WHERE external_id='child'",
    "UPDATE messages SET reactions_json='[]'", "UPDATE media SET original_name='other.jpg'",
])
def test_database_metadata_matches_exports(files, tmp_path, statement):
    path = tmp_path / "edit.db"
    path.write_bytes(files["vault.db"])
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(statement)
        conn.commit()
    files["vault.db"] = path.read_bytes()
    with pytest.raises(VerificationError):
        verify_bundle(_write(tmp_path, files))


def test_legacy_v1_without_any_caption_column(files, tmp_path):
    rows = _rows(files["archive.csv"])
    assert rows[0][-1] == "media_caption"
    files["archive.csv"] = _csv([row[:-1] for row in rows])
    # A modern export must contain the caption column promised by the JSON.
    with pytest.raises(VerificationError):
        verify_bundle(_write(tmp_path, files))
    archive = json.loads(files["archive.json"])
    for chat in archive["chats"]:
        for msg in chat["messages"]:
            msg.pop("media_caption")
    files["archive.json"] = json.dumps(archive)
    assert verify_bundle(_write(tmp_path, files))["messages_count"] == 4
