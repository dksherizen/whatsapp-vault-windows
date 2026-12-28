"""Describe known iOS system events without changing the original message text."""
import re


def readable_type(message):
    """Describe an empty row without inventing message text or a missing file."""
    kind = message.get("message_type") or "text"
    if message.get("media_sha256") or (message.get("body") or "").strip() or (message.get("media_caption") or "").strip():
        return kind
    if kind in {"image", "photo", "video", "audio", "voice", "document", "sticker", "attachment"}:
        return "attachment not saved"
    if kind == "text":
        return "unsupported message"
    return kind


def event_label(message):
    if message.get("message_type") != "system":
        return ""
    text = (message.get("body") or "").strip()
    event = message.get("ios_group_event")
    if event == 3:
        return "Member left"
    if event == 7:
        return "Member removed"
    if event == 26 or (event is None and text in {"86400", "604800", "7776000"}):
        if text == "0":
            return "Disappearing timer turned off"
        if re.fullmatch(r"[1-9][0-9]{0,8}", text):
            duration = int(text)
            for unit, size in (("hour", 3600), ("minute", 60), ("second", 1)):
                if duration % size == 0:
                    count = duration // size
                    return f"Disappearing timer set to {count} {unit}" + ("s" if count != 1 else "")
    if re.fullmatch(r"[0-9]+@lid", text):
        return "Group member event (action unknown)"
    return ""
