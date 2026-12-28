"""Review and append older, minute-precision New York WhatsApp CSV exports."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from .db import compute_fingerprint
from .reader import DEFAULT_ZONE, zone

SOURCE = "legacy_csv"
_PLACEHOLDER = re.compile(r"^\[(?:media|photo|video|document|no text)\]\s*")
_ATTACHMENTS = {"image", "photo", "video", "audio", "voice", "document", "sticker", "attachment"}


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


@lru_cache(maxsize=4096)
def minutes(value):
    """Return zero, one or two real UTC minutes for a local wall clock."""
    try:
        local = datetime.fromisoformat(value)
    except ValueError:
        for fmt in ("%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%m/%d/%y %H:%M",
                    "%m/%d/%y %I:%M %p", "%m/%d/%Y %H:%M:%S", "%Y-%m-%d %I:%M %p"):
            try:
                local = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        else:
            return ()
    if local.tzinfo or ":" not in value:
        return ()
    tz = zone(DEFAULT_ZONE)
    local = local.replace(second=0, microsecond=0)
    possible = set()
    for fold in (0, 1):
        stamp = int(local.replace(tzinfo=tz, fold=fold).timestamp())
        if datetime.fromtimestamp(stamp, tz).replace(tzinfo=None) == local:
            possible.add(stamp // 60)
    return tuple(sorted(possible))


def _rows(path):
    with path.open("rb") as stream:
        encoding = "utf-16" if stream.read(2) in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        with path.open(encoding=encoding, newline="") as stream:
            reader = csv.reader(stream, strict=True)
            fields = [normalize(k) for k in next(reader, [])]
            if (len(fields) != 5 or fields[0] not in {
                "datetime", "datetime (local time)", "datetime (america/new_york)",
                "datetime (america/new_york, to the minute)",
            } or fields[1:] != ["chat", "sender", "message", "in reply to"]):
                raise ValueError("Expected CSV columns datetime, chat, sender, message, in reply to.")
            for row in reader:
                if row:
                    yield row
    except (csv.Error, UnicodeError):
        raise ValueError("Could not parse this CSV. Use a UTF-8 or UTF-16 export with quoted multiline messages.") from None


def _key(jid, minute, outgoing, text):
    # Fixed-size keys avoid retaining an extra copy of the vault's chat text.
    return hashlib.sha256(json.dumps([jid, minute, bool(outgoing), normalize(text)],
                                     ensure_ascii=False).encode()).digest()


def _pair(candidates, keys, used):
    """Consume one row at most, without guessing between two daylight-saving minutes."""
    choices = []
    for key in keys:
        bucket = candidates.get(key)
        while bucket and bucket[-1] in used:
            bucket.pop()
        if bucket:
            choices.append(bucket)
    if len(choices) != 1:
        return False
    used.add(choices[0].pop())
    return True


def review(db, filename, *, confirmed_plan=None):
    """Recompute the entire plan under the writer lock before accepting a confirmation."""
    if not isinstance(filename, str) or not filename or "\x00" in filename:
        raise ValueError("Select a CSV file.")
    path = Path(filename)
    if not path.is_absolute() or path.suffix.lower() != ".csv" or not path.is_file():
        raise ValueError("Select an existing CSV file.")
    started = time.time()
    result = dict(rows=0, new=0, matched=0, matched_attachments=0, uncertain_attachments=0, duplicates=0, invalid=0,
                  ambiguous_chats=0, ambiguous_times=0, new_chats=0, source=SOURCE)
    with db.atomic_import():
        lookup = defaultdict(list)
        for cid, jid, title in db._conn.execute("SELECT id,jid,title FROM chats"):
            lookup[normalize(title)].append((cid, jid))
        seen, fingerprints, paired = set(), set(), set()
        existing, attachments = defaultdict(list), defaultdict(list)
        bare = Counter()
        created, changed = {}, set()
        review = hashlib.sha256(str(path.resolve()).encode())
        review.update(json.dumps([db.get_setting("sync_folder"), db.get_setting("sync_v2_id"),
                                  db.get_sync_filter()], sort_keys=True).encode())
        indexed = set()
        for row in _rows(path):
            result["rows"] += 1
            review.update(json.dumps(row, ensure_ascii=False).encode())
            if len(row) != 5 or any("\x00" in v for v in row):
                result["invalid"] += 1
                continue
            date, title, sender, body, reply = row
            title, sender = title.strip(), sender.strip()
            name = normalize(title)
            times = minutes(date.strip())
            if not name or not sender or not body.strip() or not times:
                result["invalid"] += 1
                continue
            if len(lookup[name]) > 1:
                result["ambiguous_chats"] += 1
                continue
            if lookup[name]:
                cid, jid = lookup[name][0]
                if cid not in indexed:
                    indexed.add(cid)
                    for mid, stamp, mine, text, caption, fp, kind, sha in db._conn.execute(
                        "SELECT id,timestamp,from_me,body,media_caption,fingerprint,message_type,media_sha256 "
                        "FROM messages WHERE chat_id=?", (cid,)
                    ):
                        minute = int(stamp // 60)
                        value = normalize(text or caption or "")
                        stripped = _PLACEHOLDER.sub("", value, count=1)
                        if sha or kind in _ATTACHMENTS or not value or caption or value != stripped:
                            attachments[_key(jid, minute, mine, "")].append(mid)
                        if stripped:
                            existing[_key(jid, minute, mine, stripped)].append(mid)
                        if caption and text and caption != text:
                            existing[_key(jid, minute, mine, caption)].append(mid)
                            existing[_key(jid, minute, mine, text + "\n" + caption)].append(mid)
                        if int(round(stamp)) // 60 != minute:
                            fingerprints.add(fp)
            else:
                jid = "legacy-" + hashlib.sha256(name.encode()).hexdigest() + "@local.export"
                cid = created.get(jid)
            outgoing = normalize(sender) == "me"
            value = normalize(body)
            stripped = _PLACEHOLDER.sub("", value, count=1)
            keys = tuple(_key(jid, minute, outgoing, stripped) for minute in times)
            review.update(keys[0])
            if stripped != value:
                # Resolve exact captions before generic placeholders, regardless
                # of CSV order. An unmatched marker is never a new text message.
                if not stripped:
                    bare[keys] += 1
                elif _pair(existing, keys, paired):
                    result["matched_attachments"] += 1
                else:
                    result["uncertain_attachments"] += 1
                continue
            if any(k in existing for k in keys):
                result["matched"] += 1
                continue
            if len(times) != 1:
                result["ambiguous_times"] += 1
                continue
            key = keys[0]
            if key in seen:
                result["duplicates"] += 1
                continue
            seen.add(key)
            timestamp = times[0] * 60
            # Older fingerprints round fractional seconds at the minute boundary.
            if compute_fingerprint(jid, outgoing, timestamp, body) in fingerprints:
                result["matched"] += 1
                continue
            result["new"] += 1
            review.update(b"append")
            if not lookup[name] and jid not in created:
                if db.get_chat_by_jid(jid):
                    raise ValueError("A previous CSV chat changed its name. Review the chat titles before importing.")
                cid = db.upsert_chat(jid, title=title) if confirmed_plan is not None else None
                created[jid] = cid
                result["new_chats"] += 1
            if confirmed_plan is not None:
                inserted = db.insert_message(chat_jid=jid, _prepared_chat_id=cid, timestamp=timestamp,
                                             from_me=outgoing, sender_name=sender, body=body, reply_preview=reply,
                                             source=SOURCE, insert_only=True, refresh_chat_stats=False)
                if not inserted.inserted:
                    raise ValueError("A CSV row conflicted with an existing message. No rows were imported.")
                changed.add(cid)
        for keys, count in bare.items():
            for _ in range(count):
                if _pair(attachments, keys, paired):
                    result["matched_attachments"] += 1
                else:
                    result["uncertain_attachments"] += 1
        review.update(json.dumps(result, sort_keys=True).encode())
        result["plan"] = review.hexdigest()
        if confirmed_plan is not None:
            if confirmed_plan != result["plan"]:
                raise ValueError("The file, vault or sync settings changed. Preview the CSV again.")
            db.refresh_imported_chat_stats(changed)
    if confirmed_plan is not None and changed:
        db.record_sync_run(source=SOURCE, started_at=started, messages_added=result["new"],
                           messages_skipped=result["rows"] - result["new"])
    return result
