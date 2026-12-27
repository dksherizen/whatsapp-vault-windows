"""Filename evidence for official one-chat exports, independent of shared blob metadata."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

# iOS inserts invisible directional marks, especially in right-to-left locales.
CLEAN_MARKS_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def basename(name: str) -> str:
    return name.replace("\\", "/").rsplit("/", 1)[-1]


def media_key(name: str) -> str:
    clean = CLEAN_MARKS_RE.sub("", basename(name)).replace("\u202f", " ")
    return unicodedata.normalize("NFC", clean).casefold()


def attachment_id(key: str, message: Mapping[str, Any]) -> str:
    """Keep the existing TXT/ZIP identity stable, including when the file is missing."""
    identity = json.dumps([key, message["timestamp"], message["sender_name"], message["body"]])
    return "wa-attachment:" + hashlib.sha256(identity.encode()).hexdigest()


def confirmed_name(original: str, jid: str, message: Mapping[str, Any]) -> str | None:
    """Reveal only a normalized basename bound to this official export message."""
    if not original or message["source"] != "wa_export" or not jid.endswith("@local.export"):
        return None
    key = media_key(original)
    if key and message["external_id"] == attachment_id(key, message):
        return key
    return None
