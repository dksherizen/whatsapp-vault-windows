"""Search the two local FTS5 indexes as one message, including its attachment."""

from __future__ import annotations

import html
import re
import sqlite3
import uuid
from contextlib import closing
from typing import Any


def search_terms(query: str) -> list[str]:
    """Use the same word boundaries and accent folding as the existing indexes."""
    if not query:
        return []
    if len(query) > 512:
        raise ValueError("Search up to 512 characters at a time.")

    # SQLite exposes its tokenizer through fts5vocab. Keep the user's query out
    # of the vault and its WAL, including when an import is in progress.
    with closing(sqlite3.connect(":memory:")) as scratch:
        scratch.execute("CREATE VIRTUAL TABLE input USING fts5(text, tokenize='unicode61')")
        scratch.execute("CREATE VIRTUAL TABLE words USING fts5vocab(input, 'instance')")
        scratch.execute("INSERT INTO input VALUES (?)", (query,))
        tokens = [row[0] for row in scratch.execute("SELECT term FROM words ORDER BY offset")]
    if not tokens:
        return []
    # Operators in chat text are literal words. Only the last word is a prefix.
    terms = ['"' + token.replace('"', '""') + '"' for token in tokens]
    terms[-1] += "*"
    return list(dict.fromkeys(terms))


def _snippet(text: str, marker: str, limit: int = 180) -> str:
    """Escape all stored text. Only SQLite's per-request markers produce HTML."""
    if not text:
        return ""
    # FTS5 limits *tokens*. A single URL or unbroken word can still be huge.
    parts = re.sub(r"\s+", " ", text).strip().split(marker)
    if len(parts[0]) > limit // 3 and sum(map(len, parts)) > limit:
        parts[0] = "…" + parts[0][-(limit // 3):]
    out = []
    for i, part in enumerate(parts):
        value = html.escape(part[:limit])
        out.append(f"<mark>{value}</mark>" if i % 2 else value)
        limit -= len(part)
        if limit <= 0:
            if limit < 0 or i + 1 < len(parts):
                out.append("…")
            break
    return "".join(out)


def search_rows(
    conn: sqlite3.Connection,
    terms: list[str],
    *,
    chat_id: int | None,
    media_only: bool,
    before: tuple[float, int] | None,
    limit: int,
    preview: bool,
) -> list[dict[str, Any]]:
    """Find a stable page of IDs first, then fetch only that page's previews."""
    params: dict[str, Any] = {
        "all": " AND ".join(terms), "any": " OR ".join(terms),
        "limit": limit, "marker": uuid.uuid4().hex,
    }
    filters = []
    if chat_id is not None:
        filters.append("m.chat_id = :chat_id")
        params["chat_id"] = int(chat_id)
    if media_only:
        filters.append("m.media_sha256 IS NOT NULL")
    if before is not None:
        filters.append("(m.timestamp, m.id) < (:ts, :mid)")
        params["ts"], params["mid"] = before
    scope = " AND ".join(filters) or "1"

    # All-text matches use FTS5's native AND. For attachments containing at
    # least one term, each remaining term may occur in either index. Restrict
    # both probes to this exact pair of rows, even for a reused attachment.
    cross_check = ""
    if len(terms) > 1:
        # Materialize each word's postings once. A correlated MATCH would
        # rebuild the prefix list for every attachment, even for repeated files.
        for i, term in enumerate(terms):
            params[f"word{i}"] = term
            cross_check += f"""
                AND (f.rowid IN (SELECT rowid FROM media_enrichments_fts(:word{i}))
                     OR m.id IN (SELECT rowid FROM messages_fts(:word{i})))
            """

    # Browser rows need no original file names, full messages or documents.
    columns = "m.id, m.chat_id, m.timestamp, m.sender_name"
    joins = ""
    if not preview:
        columns = """
            m.*, c.jid AS chat_jid, c.is_group AS chat_is_group,
            md.ext AS media_ext, md.mime_type AS media_mime_type, md.original_name AS media_original_name,
            me.kind AS enrich_kind, me.status AS enrich_status, me.summary AS enrich_summary,
            me.transcript AS enrich_transcript, me.extracted_text AS enrich_extracted_text
        """
        joins = """
            LEFT JOIN media md ON md.sha256 = m.media_sha256
            LEFT JOIN media_enrichments me ON me.sha256 = m.media_sha256
        """

    # A message can appear in both lists. Each is already unique by message ID
    # and sorted identically, so their first N entries suffice after deduplication.
    # Unary + prevents SQLite from performing one full prefix expansion per
    # rowid. Read the matching postings once and generate snippets only on page.
    sql = f"""
        WITH text_hits AS (
            SELECT m.id, m.timestamp, NULL AS enrichment_id
            FROM messages_fts(:all) f JOIN messages m ON m.id = f.rowid
            WHERE {scope}
            ORDER BY m.timestamp DESC, m.id DESC LIMIT :limit
        ), attachment_hits AS (
            SELECT m.id, m.timestamp, f.rowid AS enrichment_id
            FROM media_enrichments_fts(:any) f
            JOIN media_enrichments e ON e.sha256 = f.sha256
            JOIN messages m ON m.media_sha256 = f.sha256
            WHERE lower(e.status) = 'completed'
              AND e.summary = f.summary AND e.transcript = f.transcript AND e.extracted_text = f.extracted_text
              AND {scope} {cross_check}
            ORDER BY m.timestamp DESC, m.id DESC LIMIT :limit
        ), page AS (
            SELECT id, timestamp, MAX(enrichment_id) AS enrichment_id
            FROM (SELECT * FROM text_hits UNION ALL SELECT * FROM attachment_hits)
            GROUP BY id, timestamp
            ORDER BY timestamp DESC, id DESC LIMIT :limit
        ), text_previews AS (
            SELECT rowid AS mid,
                   snippet(messages_fts, 0, :marker, :marker, '…', 24) AS body_hit,
                   snippet(messages_fts, 1, :marker, :marker, '…', 24) AS sender_hit,
                   snippet(messages_fts, 2, :marker, :marker, '…', 24) AS caption_hit
            FROM messages_fts(:any) WHERE +rowid IN (SELECT id FROM page) LIMIT :limit
        ), attachment_previews AS (
            SELECT rowid AS eid,
                   snippet(media_enrichments_fts, 1, :marker, :marker, '…', 24) AS summary_hit,
                   snippet(media_enrichments_fts, 2, :marker, :marker, '…', 24) AS transcript_hit,
                   snippet(media_enrichments_fts, 3, :marker, :marker, '…', 24) AS document_hit
            FROM media_enrichments_fts(:any) WHERE +rowid IN (SELECT enrichment_id FROM page) LIMIT :limit
        )
        SELECT {columns}, c.title AS chat_title,
               substr(m.body, 1, 120) AS body_preview, sender_hit, body_hit, caption_hit,
               summary_hit, transcript_hit, document_hit
        FROM page JOIN messages m ON m.id = page.id JOIN chats c ON c.id = m.chat_id
        LEFT JOIN text_previews ON mid = page.id
        LEFT JOIN attachment_previews ON eid = page.enrichment_id
        {joins}
        ORDER BY page.timestamp DESC, page.id DESC
    """
    rows = []
    marker = params["marker"]
    for row in conn.execute(sql, params):
        item = dict(row)
        body = item.pop("body_preview")
        # SQLite returns the start of a field when none of its terms match.
        # Only show marked fields, with a short context for sender-only hits.
        fields = ("sender_hit", "body_hit", "caption_hit", "summary_hit", "transcript_hit", "document_hit")
        excerpts = [item.pop(field) or "" for field in fields]
        matched = list(dict.fromkeys(s for s in excerpts if marker in s))
        limit_per_field = 360 // max(2, len(matched))
        snippets = [_snippet(s, marker, limit_per_field) for s in matched]
        if matched == [excerpts[0]] and body and body != item["sender_name"]:
            snippets.append(html.escape(body))
        item["snippet_html"] = " · ".join(snippets)
        rows.append(item)
    return rows
