"""Offline HTML, JSON, CSV, and Portable ZIP Backup Bundle exporters."""

from __future__ import annotations

import base64
import csv
import hashlib
import html
import io
import json
import secrets
import sqlite3
import tempfile
import time
import zipfile
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .ai_archive import build_ai_archive, spreadsheet_text
from .db import VaultDB
from .media import SHA256_RE, base_media_type, valid_media_path
from .system_events import readable_type

MAX_INLINE_MEDIA_BYTES = 4 * 1024 * 1024
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _utc(ts: float) -> datetime:
    # Avoid platform limits on negative Unix times, especially on Windows.
    return _EPOCH + timedelta(seconds=float(ts or 0.0))


def _fmt_iso(ts: float) -> str:
    return _utc(ts).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fmt_date(ts: float) -> str:
    dt = _utc(ts)
    return f"{dt:%B %d}, {dt.year:04d}"


def _fmt_time(ts: float) -> str:
    return _utc(ts).strftime("%H:%M")


@dataclass
class _Archive:
    chat_id: int | None
    chats: list[dict[str, Any]]
    messages: dict[int, list[dict[str, Any]]]
    exported_at: str

    @property
    def scope(self) -> str:
        return "full_archive" if self.chat_id is None else f"chat:{self.chat_id}"

    @property
    def message_count(self) -> int:
        return sum(map(len, self.messages.values()))


def _collect(db: VaultDB, chat_id: int | None) -> _Archive:
    if chat_id is not None:
        ch = db.get_chat(int(chat_id))
        if not ch:
            raise ValueError(f"Chat not found: {chat_id}")
        chats = [ch]
    else:
        chats = db.list_chats(limit=None)
    messages_by_chat: dict[int, list[dict[str, Any]]] = {}
    for ch in chats:
        cid = int(ch["id"])
        messages_by_chat[cid] = db.get_chat_messages(cid, limit=None, scoped_export=chat_id is not None)
    return _Archive(chat_id, chats, messages_by_chat, _fmt_iso(time.time()))


def _reaction_labels(msg: dict[str, Any]) -> list[str]:
    reactions = msg.get("reactions")
    if not isinstance(reactions, list):
        return []
    return [str(r.get("emoji") or "") if isinstance(r, dict) else str(r) for r in reactions]


def export_json(db: VaultDB, chat_id: int | None = None) -> bytes:
    """Export one chat or the full archive as structured UTF-8 JSON."""
    return _render_json(_collect(db, chat_id), extended=True)


def _render_json(archive: _Archive, *, extended=False) -> bytes:
    media_seen: dict[str, dict[str, Any]] = {}
    chat_entries: list[dict[str, Any]] = []

    for ch in archive.chats:
        cid = int(ch["id"])
        msgs = archive.messages[cid]
        clean_msgs = []
        for m in msgs:
            sha = m.get("media_sha256")
            if sha and sha not in media_seen:
                rel = m.get("media_rel_path") or ""
                media_seen[sha] = {
                    "sha256": sha,
                    "mime_type": m.get("media_mime_type"),
                    "ext": m.get("media_ext"),
                    "size_bytes": m.get("media_size_bytes"),
                    "original_name": m.get("media_original_name"),
                    "rel_path": f"media/{rel}" if valid_media_path(sha, rel) else None,
                }
            clean_msgs.append({
                "id": m["id"],
                "external_id": m.get("external_id"),
                "timestamp": m["timestamp"],
                "timestamp_iso": _fmt_iso(m["timestamp"]),
                "sender_name": m.get("sender_name"),
                "sender_jid": m.get("sender_jid"),
                "from_me": bool(m.get("from_me")),
                "message_type": readable_type(m) if extended else m.get("message_type"),
                **({"ios_message_type": m.get("ios_message_type")} if extended else {}),
                "body": m.get("body"),
                "reply_to_external_id": m.get("reply_to_external_id"),
                "reply_preview": m.get("reply_preview"),
                "reactions": m.get("reactions", []),
                "media_sha256": sha,
                "media_caption": m.get("media_caption"),
                "source": m.get("source"),
            })
        chat_entries.append({
            "id": cid,
            "jid": ch["jid"],
            "title": ch["title"],
            "is_group": bool(ch["is_group"]),
            "message_count": len(clean_msgs),
            "messages": clean_msgs,
        })

    doc = {
        "exported_by": "WhatsApp Vault",
        "exported_at": archive.exported_at,
        "scope": archive.scope,
        "chats_count": len(chat_entries),
        "messages_count": archive.message_count,
        "media_count": len(media_seen),
        "chats": chat_entries,
        "media": list(media_seen.values()),
    }
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def export_csv(db: VaultDB, chat_id: int | None = None) -> bytes:
    """Export one chat or the full archive as UTF-8 CSV with Excel BOM."""
    return _render_csv(_collect(db, chat_id), extended=True)


ARCHIVE_CSV_COLUMNS = [
    "timestamp_iso", "chat_title", "chat_jid", "sender_name", "from_me", "message_type",
    "body", "reply_preview", "media_filename", "media_sha256", "reactions", "source", "media_caption",
]


def archive_csv_row(ch: dict[str, Any], m: dict[str, Any], filename: str) -> list[str]:
    """Project the root CSV consistently for standalone downloads and ZIP checks."""
    return [
        _fmt_iso(m["timestamp"]), ch["title"], ch["jid"], m.get("sender_name") or "",
        "true" if m.get("from_me") else "false", m.get("message_type") or "text",
        m.get("body") or "", m.get("reply_preview") or "", filename,
        m.get("media_sha256") or "", " ".join(_reaction_labels(m)).strip(),
        m.get("source") or "", m.get("media_caption") or "",
    ]


def _render_csv(archive: _Archive, *, extended=False) -> bytes:
    # The Excel dialect's CRLF also quotes a bare CR inside a message.
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, dialect="excel")
    # Keep the strictly verified portable v1 ZIP projection unchanged.
    writer.writerow(ARCHIVE_CSV_COLUMNS + (["ios_message_type"] if extended else []))
    for ch in archive.chats:
        for m in archive.messages[int(ch["id"])]:
            row = archive_csv_row(ch, m, m.get("media_original_name") or "")
            if extended:
                row[ARCHIVE_CSV_COLUMNS.index("message_type")] = readable_type(m)
                row.append(m.get("ios_message_type"))
            writer.writerow(map(spreadsheet_text, row))
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _render_media_html(
    db: VaultDB,
    msg: dict[str, Any],
    *,
    embed_media: bool,
) -> str:
    sha = msg.get("media_sha256")
    rel = msg.get("media_rel_path")
    if not sha:
        return ""
    mime = base_media_type(msg.get("media_mime_type"))
    orig = html.escape(msg.get("media_original_name") or f"attachment.{msg.get('media_ext') or 'bin'}")

    unavailable = f'<div class="media-cap">{orig} · Attachment missing or damaged.</div>'
    if not valid_media_path(sha, rel):
        return unavailable
    src_url = f"media/{rel}"
    if embed_media:
        blob_path = db.media_store.resolve_rel_path(rel)
        if not blob_path:
            return unavailable
        if blob_path.stat().st_size > MAX_INLINE_MEDIA_BYTES:
            return (
                f'<div class="media-cap">{orig} · Too large for inline display. '
                'Export a Portable ZIP to include this file.</div>'
            )
        blob = blob_path.read_bytes()
        if hashlib.sha256(blob).hexdigest() != sha:
            return unavailable
        b64 = base64.b64encode(blob).decode("ascii")
        src_url = f"data:{mime};base64,{b64}"

    if mime.startswith("image/"):
        return f'<div class="media-box"><img src="{src_url}" alt="{orig}" loading="lazy"></div>'
    if mime.startswith("audio/"):
        return (
            f'<div class="media-box"><audio controls preload="none" src="{src_url}"></audio>'
            f'<div class="media-cap">{orig}</div></div>'
        )
    if mime.startswith("video/"):
        return (
            f'<div class="media-box"><video controls preload="none" src="{src_url}"></video>'
            f'<div class="media-cap">{orig}</div></div>'
        )
    return f'<div class="media-doc"><a href="{src_url}" download="{orig}">Document: {orig}</a></div>'


def export_html(
    db: VaultDB,
    chat_id: int | None = None,
    *,
    embed_media: bool = True,
) -> bytes:
    """Render a self-contained, searchable Offline HTML Archive with print support."""
    return _render_html(db, _collect(db, chat_id), embed_media=embed_media)


def _render_html(db: VaultDB, archive: _Archive, *, embed_media: bool) -> bytes:
    chats = archive.chats
    title_label = chats[0]["title"] if archive.chat_id is not None else "WhatsApp Vault Archive"
    total_msgs = archive.message_count
    nonce = secrets.token_urlsafe(20)
    media_source = "data:" if embed_media else "'self' file:"

    nav_items: list[str] = []
    sections: list[str] = []

    for ch in chats:
        cid = int(ch["id"])
        msgs = archive.messages[cid]
        safe_title = html.escape(ch["title"])
        badge = "Group" if ch["is_group"] else "Direct"
        nav_items.append(
            f'<a class="nav-item" href="#chat-{cid}">'
            f'<span class="nav-title">{safe_title}</span>'
            f'<span class="nav-meta">{badge} · {len(msgs)}</span></a>'
        )

        bubbles: list[str] = []
        last_day = ""
        for m in msgs:
            day = _fmt_date(m["timestamp"])
            if day != last_day:
                bubbles.append(f'<div class="day-divider"><span>{html.escape(day)}</span></div>')
                last_day = day

            side = "out" if m.get("from_me") else "in"
            sender_html = (
                f'<div class="sender">{html.escape(m.get("sender_name") or "")}</div>'
                if (ch["is_group"] and not m.get("from_me"))
                else ""
            )
            reply_html = (
                f'<div class="reply-quote">{html.escape(m["reply_preview"])}</div>'
                if m.get("reply_preview")
                else ""
            )
            media_html = _render_media_html(db, m, embed_media=embed_media)
            body = m.get("body") or ""
            caption = m.get("media_caption") or ""
            body_html = "".join(
                f'<div dir="auto" class="body">{html.escape(text)}</div>'
                for text in (body, caption if caption != body else "") if text
            )
            reacts = _reaction_labels(m)
            react_html = ""
            if reacts:
                pills = "".join(f'<span class="rx">{html.escape(r)}</span>' for r in reacts)
                react_html = f'<div class="reactions">{pills}</div>'

            time_str = _fmt_time(m["timestamp"])
            search = " ".join(filter(None, (
                m.get("sender_name"), m.get("reply_preview"), m.get("media_original_name"),
                body, caption if caption != body else "",
            )))
            bubbles.append(
                f'<article class="msg {side}" data-search="{html.escape(search)}">'
                f'{sender_html}{reply_html}{media_html}{body_html}'
                f'<div class="meta">{time_str}</div>{react_html}</article>'
            )

        sections.append(
            f'<section class="chat-section" id="chat-{cid}">'
            f'<header class="chat-head"><h2>{safe_title}</h2>'
            f'<span>{badge} · {len(msgs)} messages</span></header>'
            f'<div class="timeline">{"".join(bubbles) or "<p class=empty>No messages.</p>"}</div>'
            f'</section>'
        )

    sidebar_html = (
        f'<aside class="sidebar"><div class="brand">WhatsApp Vault</div>'
        f'<div class="brand-sub">{len(chats)} chats · {total_msgs} messages</div>'
        f'<nav>{"".join(nav_items)}</nav></aside>'
        if len(chats) > 1
        else ""
    )

    doc_html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none'; form-action 'none';
  img-src {media_source}; media-src {media_source}; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title_label)} — Offline Archive</title>
<style nonce="{nonce}">
  :root {{
    --bg: #f6f7f5; --surface: #ffffff; --ink: #111827; --muted: #5b6472;
    --border: #e5e7eb; --accent: #0f766e; --out: #d9f3ec; --in: #ffffff;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--ink); line-height: 1.5; }}
  .layout {{ display: flex; min-height: 100vh; }}
  .sidebar {{ width: 280px; background: var(--surface); border-right: 1px solid var(--border);
              padding: 20px 14px; position: sticky; top: 0; height: 100vh; overflow-y: auto; flex-shrink: 0; }}
  .brand {{ font-weight: 700; font-size: 17px; color: var(--accent); }}
  .brand-sub {{ font-size: 12px; color: var(--muted); margin: 4px 0 16px; }}
  .nav-item {{ display: block; padding: 9px 10px; border-radius: 8px; text-decoration: none;
               color: var(--ink); margin-bottom: 4px; }}
  .nav-item:hover {{ background: #eef6f4; }}
  .nav-title {{ display: block; font-weight: 600; font-size: 14px; }}
  .nav-meta {{ font-size: 12px; color: var(--muted); }}
  main {{ flex: 1; width: 100%; min-width: 0; max-width: 900px; margin: 0 auto; padding: 24px 20px 64px; }}
  .topbar {{ display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
             background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
             padding: 14px 16px; margin-bottom: 20px; position: sticky; top: 12px; z-index: 10; }}
  .topbar input {{ flex: 1 1 220px; min-width: 0; padding: 9px 12px; border: 1px solid var(--border);
                   border-radius: 8px; font-size: 14px; }}
  .topbar .stamp {{ font-size: 12px; color: var(--muted); }}
  .chat-section {{ margin-bottom: 36px; scroll-margin-top: 130px; }}
  .chat-head {{ display: flex; justify-content: space-between; align-items: baseline;
                border-bottom: 1px solid var(--border); padding-bottom: 8px; margin-bottom: 16px; }}
  .chat-head h2 {{ margin: 0; font-size: 20px; }}
  .chat-head span {{ font-size: 13px; color: var(--muted); }}
  .timeline {{ display: flex; flex-direction: column; gap: 8px; }}
  .day-divider {{ text-align: center; margin: 12px 0; }}
  .day-divider span {{ background: #e8eceb; color: #374151; font-size: 12px; font-weight: 600;
                       padding: 4px 12px; border-radius: 999px; }}
  .msg {{ max-width: 76%; padding: 10px 13px; border-radius: 14px; border: 1px solid var(--border);
          box-shadow: 0 1px 2px rgba(0,0,0,0.03); }}
  .msg.in {{ align-self: flex-start; background: var(--in); border-top-left-radius: 4px; }}
  .msg.out {{ align-self: flex-end; background: var(--out); border-color: #bfe6dc; border-top-right-radius: 4px; }}
  .sender {{ font-size: 12px; font-weight: 700; color: var(--accent); margin-bottom: 3px; }}
  .reply-quote {{ font-size: 12px; color: var(--muted); border-left: 3px solid var(--accent);
                  padding: 3px 8px; margin-bottom: 6px; background: rgba(15,118,110,0.06); border-radius: 4px; }}
  .body {{ font-size: 14.5px; white-space: pre-wrap; word-break: break-word; }}
  .meta {{ font-size: 11px; color: var(--muted); text-align: right; margin-top: 4px; }}
  .reactions {{ display: flex; gap: 4px; margin-top: 4px; }}
  .rx {{ font-size: 12px; background: var(--surface); border: 1px solid var(--border);
         border-radius: 999px; padding: 1px 6px; }}
  .media-box img, .media-box video {{ max-width: min(100%, 340px); max-height: 360px; border-radius: 8px; display: block; margin-bottom: 6px; }}
  .media-box audio {{ max-width: min(100%, 300px); display: block; margin-bottom: 4px; }}
  .media-cap {{ font-size: 11px; color: var(--muted); }}
  .media-doc a {{ color: var(--accent); font-weight: 600; font-size: 13px; }}
  .nav-title, .msg, .chat-head {{ overflow-wrap: anywhere; }}
  [hidden] {{ display: none !important; }}
  @media print {{
    .sidebar, .topbar {{ display: none; }}
    body {{ background: #fff; }}
    .msg {{ break-inside: avoid; box-shadow: none; }}
  }}
  @media (max-width: 820px) {{
    .layout {{ flex-direction: column; }}
    .sidebar {{ width: 100%; height: auto; position: static; }}
    .msg {{ max-width: 92%; }}
  }}
</style>
</head>
<body>
<div class="layout">
  {sidebar_html}
  <main>
    <div class="topbar">
      <input id="q" type="search" placeholder="Search messages, people and files…" aria-label="Search archive">
      <span class="stamp" id="count" role="status">{total_msgs} messages · UTC · Exported {archive.exported_at}</span>
    </div>
    <p id="no-results" hidden>No matching messages. Try a different search.</p>
    {"".join(sections) or '<p>No chats in this archive.</p>'}
  </main>
</div>
<script nonce="{nonce}">
(function() {{
  const input = document.getElementById('q');
  const count = document.getElementById('count');
  const stamp = count.textContent;
  const links = document.querySelectorAll('.nav-item');
  const sections = document.querySelectorAll('.chat-section');
  const normalize = value => value.normalize('NFKC').toLowerCase().replace(/\\s+/g, ' ');
  input.addEventListener('input', function() {{
    const term = normalize(input.value.trim());
    let visible = 0;
    sections.forEach((section, i) => {{
      const titleMatch = !term || normalize(section.querySelector('h2').textContent).includes(term);
      let divider, matches = 0;
      for (const el of section.querySelector('.timeline').children) {{
        if (el.classList.contains('day-divider')) {{
          divider = el;
          divider.hidden = !!term;
        }} else if (el.classList.contains('msg')) {{
          el.hidden = !titleMatch && !normalize(el.dataset.search).includes(term);
          if (!el.hidden) {{
            if (divider) divider.hidden = false;
            matches++;
          }}
        }}
      }}
      section.hidden = !!term && !matches;
      if (links[i]) links[i].hidden = section.hidden;
      visible += matches;
    }});
    document.getElementById('no-results').hidden = !term || !!visible;
    count.textContent = term ? visible + ' matching messages · UTC' : stamp;
  }});
}})();
</script>
</body>
</html>
"""
    return doc_html.encode("utf-8")


def _write_documents(
    zf: zipfile.ZipFile,
    db: VaultDB,
    chat_id: int | None,
    media: dict[str, tuple[str, int]],
    include_ai_archive: bool,
) -> None:
    # Collect once, then release each rendered document before generating the next.
    archive = _collect(db, chat_id)
    for messages in archive.messages.values():
        for msg in messages:
            sha = msg.get("media_sha256")
            if sha and sha not in media:
                media[sha] = (msg.get("media_rel_path") or "", msg["media_size_bytes"])
    manifest = {
        "bundle_format": "whatsapp-vault-portable-v1",
        "exported_at": archive.exported_at,
        "scope": archive.scope,
        "chats_count": len(archive.chats),
        "messages_count": archive.message_count,
        "media_files_count": len(media),
        "includes_vault_db": chat_id is None,
        "includes_ai_archive": include_ai_archive,
    }
    zf.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
    zf.writestr("index.html", _render_html(db, archive, embed_media=False))
    zf.writestr("archive.json", _render_json(archive))
    zf.writestr("archive.csv", _render_csv(archive))


def _write_verified_media(zf: zipfile.ZipFile, db: VaultDB, sha: str, rel: str, size: int) -> None:
    """Check the bytes as written so a changed file cannot invalidate the backup."""
    path = db.media_store.resolve_rel_path(rel) if valid_media_path(sha, rel) else None
    error = (
        f"Cannot complete Portable ZIP. Attachment {sha[:12]} is missing or damaged. "
        "Run Integrity Check and re-import the original files."
    )
    if path is None:
        raise ValueError(error)
    if path.stat().st_size != size:
        raise ValueError(f"Cannot complete Portable ZIP. Attachment {sha[:12]} has an incorrect recorded size.")
    # Most media is already compressed. Pass the size up front for ZIP64.
    info = zipfile.ZipInfo(f"media/{rel}")
    info.file_size = size
    digest = hashlib.sha256()
    written = 0
    with path.open("rb") as source, zf.open(info, "w") as target:
        while chunk := source.read(256 * 1024):
            digest.update(chunk)
            written += target.write(chunk)
    if written != size or digest.hexdigest() != sha:
        raise ValueError(error)


def _write_full_bundle(zf: zipfile.ZipFile, db: VaultDB, include_ai_archive: bool) -> dict[str, tuple[str, int]]:
    # Keep the raw database in a private temp directory, even when the ZIP
    # destination belongs to a shared folder. Every view reads the same snapshot.
    with tempfile.TemporaryDirectory(prefix="wavault-snapshot-") as tmp:
        snap = Path(tmp) / "vault.db"
        db.backup_to_file(snap)
        with closing(sqlite3.connect(str(snap))) as conn:
            # Older versions saved provider errors that could echo credentials.
            # FTS5 segments can retain deleted tokens even after VACUUM, so
            # rebuild this derived index on the private snapshot first.
            conn.execute(
                "DELETE FROM settings WHERE key IN ('enrich_api_key', 'enrich_api_base') "
                "OR key GLOB 'archive_receipts.*'"
            )
            conn.execute("UPDATE media_enrichments SET error = '' WHERE error <> ''")
            VaultDB.rebuild_media_index(conn)
            conn.commit()
            conn.execute("VACUUM")
            # Include every blob in the DB, even one registered before an import
            # was interrupted. A restored DB must pass the vault integrity check.
            media = {
                sha: (rel, size) for sha, rel, size in conn.execute("SELECT sha256, rel_path, size_bytes FROM media")
            }
            # Bulk imports commit batches before updating chat counts and previews.
            # Refresh only the private copy when a batch is visible mid-import.
            stale_counts = conn.execute("""
                SELECT 1 FROM chats c WHERE c.message_count != (
                    SELECT COUNT(*) FROM messages m WHERE m.chat_id = c.id
                ) LIMIT 1
            """).fetchone()
        with closing(VaultDB(snap, media_store=db.media_store)) as snapshot:
            if stale_counts:
                snapshot.refresh_all_chat_stats()
            _write_documents(zf, snapshot, None, media, include_ai_archive)
            if include_ai_archive:
                ai_dir = Path(tmp) / "ai-archive"
                build_ai_archive(snapshot, ai_dir, full_rebuild=True, portable=True)
                for file in sorted(ai_dir.rglob("*")):
                    if file.is_file() and not file.name.startswith("."):
                        zf.write(file, arcname=f"ai-archive/{file.relative_to(ai_dir).as_posix()}")
        zf.write(snap, arcname="vault.db")
        return media


def export_zip_bundle(
    db: VaultDB,
    dest_zip: Path,
    *,
    chat_id: int | None = None,
    include_ai_archive: bool = True,
) -> Path:
    """Atomically publish a complete portable ZIP. Single-chat bundles contain no database."""
    dest_zip = Path(dest_zip)
    resolved = dest_zip.resolve()
    if resolved in {Path(str(db.db_path) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}:
        raise ValueError("Choose a ZIP destination other than the live database.")
    if resolved.is_relative_to(db.media_store.root) and SHA256_RE.fullmatch(resolved.stem):
        raise ValueError("Choose a ZIP destination other than a vault attachment.")
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    # Stage alongside the destination so replacement stays atomic across volumes.
    with tempfile.TemporaryDirectory(dir=dest_zip.parent, prefix=".wavault-zip-") as tmp:
        staged = Path(tmp) / "archive.tmp"
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if chat_id is None:
                media = _write_full_bundle(zf, db, include_ai_archive)
            else:
                media = {}
                _write_documents(zf, db, chat_id, media, include_ai_archive=False)
            for sha, (rel, size) in sorted(media.items()):
                _write_verified_media(zf, db, sha, rel, size)
        staged.chmod(0o600)
        staged.replace(dest_zip)
    return dest_zip
