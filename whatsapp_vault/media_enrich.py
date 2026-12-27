"""Optional, SHA-256-cached AI Media Enrichment (Voice Notes, Photos & Offline Docs/PDFs).

Privacy guarantees:
- Documents (.txt, .md, .csv, .json, .docx, .pdf) are extracted 100% offline with zero API calls.
- Voice notes can be transcribed locally via faster-whisper (if installed) or via any
  user-configured OpenAI-compatible endpoint (OpenAI, Groq, local Whisper server).
- Photos/screenshots can be described & OCR'd via any user-configured OpenAI-compatible
  Vision endpoint (OpenAI, OpenRouter, local Ollama / LM Studio).
- API keys stay strictly in the local PC's SQLite settings table and are NEVER synced.
- When Work-Chats-Only sync mode is active, personal/unselected chats' media is strictly
  excluded and NEVER sent to any external API.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Optional
from urllib.parse import urlparse

from .db import VaultDB, classify_enrichment_kind, format_media_ai_text
from .media import base_media_type, guess_mime, open_media_stream, require_media_digest

MAX_DOC_CHARS = 2000
_TEXT_PREFIX_BYTES = 512 * 1024
MAX_AI_TEXT_CHARS = 2000
DEFAULT_API_BASE = "https://api.openai.com/v1"
DEFAULT_VOICE_MODEL = "whisper-1"
DEFAULT_VISION_MODEL = "gpt-4.1-mini"
_CONFIG_WRITE_LOCK = threading.RLock()

WHITESPACE_RE = re.compile(r"\s+")
PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
PDF_BT_ET_RE = re.compile(rb"BT(.*?)ET", re.DOTALL)
PDF_PAREN_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")


def is_local_whisper_available() -> bool:
    """Return True if optional local faster-whisper is installed in this Python environment."""
    return importlib.util.find_spec("faster_whisper") is not None


def _provider_origin(base: str) -> tuple[str, str, int]:
    """Validate the base before persisting it or adding a provider credential."""
    try:
        parsed = urlparse(base)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.netloc.endswith(":")
            or parsed.port == 0
            or "%" in parsed.netloc
            or any(c in "\\?#" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in base)
        ):
            raise ValueError
        return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        # urlparse exceptions may include user-provided credentials or other sensitive fields.
        raise ValueError(
            "Enter an HTTP or HTTPS API base URL without credentials, a query or a fragment."
        ) from None


def is_local_api_base(api_base: str) -> bool:
    """Return True when api_base targets localhost / 127.0.0.1 (keyless local servers like Ollama)."""
    try:
        host = (urlparse(api_base or "").hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def mask_api_key(raw: str) -> str:
    key = (raw or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "••••"
    return f"{key[:3]}…{key[-4:]}"


def _clean_text(text: str, max_chars: int = MAX_DOC_CHARS) -> str:
    cleaned = WHITESPACE_RE.sub(" ", (text or "").replace("\x00", " ")).strip()
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def _read_upload(path: Path, expected_sha256: Optional[str]) -> bytes:
    """Hash the exact payload bytes. A separate preflight check could race a file replacement."""
    payload = path.read_bytes()
    if expected_sha256 is not None:
        require_media_digest(hashlib.sha256(payload).hexdigest(), expected_sha256)
    return payload


def _extract_docx_text(stream: BinaryIO, max_chars: int = MAX_DOC_CHARS) -> str:
    with zipfile.ZipFile(stream, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("}p") or elem.tag == "p":
            runs = [
                t.text
                for t in elem.iter()
                if (t.tag.endswith("}t") or t.tag == "t") and t.text
            ]
            line = "".join(runs).strip()
            if line:
                paragraphs.append(line)
    if not paragraphs:
        # Fallback: gather all text nodes
        all_runs = [
            t.text
            for t in root.iter()
            if (t.tag.endswith("}t") or t.tag == "t") and t.text
        ]
        return _clean_text(" ".join(all_runs), max_chars=max_chars)
    return _clean_text("\n".join(paragraphs), max_chars=max_chars)


def _unescape_pdf_literal(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i]
        if b == 0x5C and i + 1 < n:  # backslash escape
            nxt = raw[i + 1]
            if nxt == ord("n"):
                out.append(0x0A)
                i += 2
            elif nxt == ord("r"):
                out.append(0x0D)
                i += 2
            elif nxt == ord("t"):
                out.append(0x09)
                i += 2
            elif nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
                i += 2
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(b)
            i += 1
    return out.decode("latin-1", errors="ignore")


def _extract_pdf_text_fallback(raw_bytes: bytes, max_chars: int = MAX_DOC_CHARS) -> str:
    """Lightweight stdlib-only PDF text stream extractor (no external dependencies)."""
    chunks: list[bytes] = [raw_bytes]
    for m in PDF_STREAM_RE.finditer(raw_bytes):
        body = m.group(1)
        try:
            chunks.append(zlib.decompress(body))
        except Exception:
            chunks.append(body)

    texts: list[str] = []
    for chunk in chunks:
        for bt in PDF_BT_ET_RE.finditer(chunk):
            block = bt.group(1)
            for lit in PDF_PAREN_RE.finditer(block):
                inner = lit.group(0)[1:-1]
                s = _unescape_pdf_literal(inner).strip()
                if s:
                    texts.append(s)
        if sum(len(t) for t in texts) >= max_chars * 2:
            break

    return _clean_text(" ".join(texts), max_chars=max_chars)


def _extract_pdf_text(stream: BinaryIO, max_chars: int = MAX_DOC_CHARS) -> str:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(stream)
        parts: list[str] = []
        total = 0
        for page in reader.pages:
            txt = page.extract_text() or ""
            if txt.strip():
                parts.append(txt.strip())
                total += len(txt)
                if total >= max_chars * 2:
                    break
        extracted = _clean_text(" ".join(parts), max_chars=max_chars)
        if extracted:
            return extracted
    except Exception:
        pass
    stream.seek(0)
    return _extract_pdf_text_fallback(stream.read(), max_chars=max_chars)


def extract_document_text(
    path: Path,
    *,
    ext: str = "",
    mime_type: str = "",
    max_chars: int = MAX_DOC_CHARS,
    expected_sha256: Optional[str] = None,
) -> str:
    """100% offline text extraction for .txt, .md, .csv, .json, .docx, and .pdf files."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Document not found: {p}")

    e = (ext or p.suffix.lstrip(".")).strip().lower()
    m = (mime_type or "").split(";", 1)[0].strip().lower()

    docx = e == "docx" or m == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    pdf = e == "pdf" or m == "application/pdf"
    text = e in ("txt", "md", "csv", "json") or m.startswith("text/") or m == "application/json"
    if not (docx or pdf or text):
        return ""
    prefix = None if docx or pdf else _TEXT_PREFIX_BYTES
    with open_media_stream(p, expected_sha256, prefix=prefix) as stream:
        if docx:
            return _extract_docx_text(stream, max_chars=max_chars)
        if pdf:
            return _extract_pdf_text(stream, max_chars=max_chars)
        raw = stream.read(_TEXT_PREFIX_BYTES)
        return _clean_text(raw.decode("utf-8", errors="replace"), max_chars=max_chars)


def _build_multipart_audio_body(
    file_path: Path,
    *,
    model: str,
    mime_type: str,
    boundary: str,
    expected_sha256: Optional[str] = None,
) -> bytes:
    crlf = b"\r\n"
    b_bound = boundary.encode("ascii")
    parts: list[bytes] = []

    for name, value in (("model", model), ("response_format", "json")):
        parts.append(b"--" + b_bound + crlf)
        parts.append(f'Content-Disposition: form-data; name="{name}"'.encode("utf-8") + crlf + crlf)
        parts.append(value.encode("utf-8") + crlf)

    fname = file_path.name.replace('"', "")
    parts.append(b"--" + b_bound + crlf)
    parts.append(
        f'Content-Disposition: form-data; name="file"; filename="{fname}"'.encode("utf-8") + crlf
    )
    parts.append(f"Content-Type: {mime_type or 'application/octet-stream'}".encode("utf-8") + crlf + crlf)
    parts.extend((_read_upload(file_path, expected_sha256), crlf))
    parts.append(b"--" + b_bound + b"--" + crlf)
    return b"".join(parts)


def transcribe_voice_local(
    path: Path, *, model_size: str = "base", expected_sha256: Optional[str] = None
) -> tuple[str, str, str]:
    """Transcribe an audio file offline using faster-whisper if installed."""
    with open_media_stream(path, expected_sha256) as stream:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        # An installed package does not imply that the model is cached. Never
        # contact a model registry as a side effect of reading a voice note.
        try:
            model = WhisperModel(model_size, device="auto", compute_type="int8", local_files_only=True)
        except OSError:
            raise RuntimeError("Install the faster-whisper base model locally before transcribing.") from None
        segments, _info = model.transcribe(stream)
        text = _clean_text(" ".join((seg.text or "").strip() for seg in segments), max_chars=MAX_AI_TEXT_CHARS)
    return (text, "faster-whisper", model_size)


class _ScopeRevoked(Exception):
    """The user deselected this media while the request was being prepared."""


class _ProviderChanged(Exception):
    """An in-progress job's provider settings are no longer current."""


class _Cancelled(Exception):
    """A queued upload was cancelled before dispatch."""


def _provider_post(
    url: str,
    body: bytes,
    *,
    operation: str,
    content_type: str,
    api_key: str,
    timeout_s: float,
    before_upload: Optional[Callable[[], None]],
    allow_plain_text: bool = False,
) -> dict[str, Any]:
    _provider_origin(url)
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": content_type, "Accept": "application/json"}, method="POST"
    )
    if (api_key or "").strip():
        # urllib copies ordinary headers to redirects, including redirects to other origins.
        req.add_unredirected_header("Authorization", f"Bearer {api_key.strip()}")
    if before_upload:
        before_upload()
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8-sig").strip()
            headers = getattr(resp, "headers", {})
            response_type = headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    except urllib.error.HTTPError as exc:
        # Providers can echo the API key or media in their response. Keep only the status.
        exc.close()
        raise RuntimeError(f"{operation} failed (HTTP {exc.code}).") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise RuntimeError(f"{operation} failed. Check the API address and connection.") from None

    # A proxy may send a successful HTTP status with a login page, an error
    # object, or a truncated response. Never cache those as transcripts.
    invalid = f"{operation} returned an invalid response."
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        if allow_plain_text and response_type in ("", "text/plain") and not raw.startswith(("{", "[", "<", '"')):
            return {"text": raw}
        raise RuntimeError(invalid) from None
    except (ValueError, RecursionError):
        raise RuntimeError(invalid) from None
    if not isinstance(parsed, dict) or parsed.get("error") is not None:
        raise RuntimeError(invalid)
    return parsed


def _provider_text(value: Any, api_key: str) -> str:
    """Validate the decoded result before it can enter the vault, FTS or shared files."""
    if isinstance(value, str):
        text = _clean_text(value, max_chars=MAX_AI_TEXT_CHARS)
        key = (api_key or "").strip()
        if text and not (key and (key in value or key in text)):
            return text
    raise RuntimeError("Provider returned empty, malformed or sensitive text.")


def transcribe_voice_api(
    path: Path,
    *,
    api_base: str,
    api_key: str,
    model: str = DEFAULT_VOICE_MODEL,
    mime_type: str = "",
    timeout_s: float = 90.0,
    before_upload: Optional[Callable[[], None]] = None,
    expected_sha256: Optional[str] = None,
) -> tuple[str, str, str]:
    """Transcribe a voice note via an OpenAI-compatible POST /audio/transcriptions endpoint."""
    base = (api_base or DEFAULT_API_BASE).strip().rstrip("/")
    url = f"{base}/audio/transcriptions"
    boundary = f"wavault-{uuid.uuid4().hex}"
    resolved_mime = base_media_type(mime_type or guess_mime(path.name))
    body = _build_multipart_audio_body(
        path, model=model, mime_type=resolved_mime, boundary=boundary, expected_sha256=expected_sha256
    )

    parsed = _provider_post(
        url, body, operation="Audio transcription", content_type=f"multipart/form-data; boundary={boundary}",
        api_key=api_key, timeout_s=timeout_s, before_upload=before_upload, allow_plain_text=True,
    )
    return (_provider_text(parsed.get("text"), api_key), "openai-compatible", model)


def describe_image_api(
    path: Path,
    *,
    api_base: str,
    api_key: str,
    model: str = DEFAULT_VISION_MODEL,
    mime_type: str = "",
    timeout_s: float = 90.0,
    before_upload: Optional[Callable[[], None]] = None,
    expected_sha256: Optional[str] = None,
) -> tuple[str, str, str]:
    """Describe and OCR an image via an OpenAI-compatible POST /chat/completions endpoint."""
    base = (api_base or DEFAULT_API_BASE).strip().rstrip("/")
    url = f"{base}/chat/completions"
    resolved_mime = base_media_type(mime_type or guess_mime(path.name))
    if not resolved_mime.startswith("image/"):
        resolved_mime = "image/jpeg"
    b64 = base64.b64encode(_read_upload(path, expected_sha256)).decode("ascii")
    data_uri = f"data:{resolved_mime};base64,{b64}"

    payload = {
        "model": model,
        "max_tokens": 300,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Provide a concise 1-2 sentence factual description of this WhatsApp image "
                            "plus any clearly visible text (OCR of receipts, whiteboards, labels, screenshots). "
                            "Return plain text only."
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": data_uri},
                    },
                ],
            }
        ],
    }
    parsed = _provider_post(
        url, json.dumps(payload).encode("utf-8"), operation="Vision API", content_type="application/json",
        api_key=api_key, timeout_s=timeout_s, before_upload=before_upload,
    )

    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise RuntimeError("Vision API returned no usable description.")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        if not all(isinstance(part, dict) and isinstance(part.get("text"), str) for part in content):
            raise RuntimeError("Vision API returned malformed content.")
        content = " ".join(part["text"] for part in content)
    return (_provider_text(content, api_key), "openai-compatible", model)


def _saved_provider(settings: dict[str, str]) -> tuple[str, str]:
    base = settings.get("enrich_api_base", "").strip() or DEFAULT_API_BASE
    return base, settings.get("enrich_api_key", "").strip()


def read_enrich_config(db: VaultDB, *, include_secret: bool = False) -> dict[str, Any]:
    """Read local Media Enrichment configuration (masks API key by default)."""
    # Read the key and provider URL together, even during a concurrent settings update.
    settings = db.get_all_settings()
    api_base, raw_key = _saved_provider(settings)
    cfg: dict[str, Any] = {
        # Retain existing provider setups. New vaults start with no API calls.
        "local_only": settings.get(
            "enrich_local_only", "0" if raw_key or is_local_api_base(api_base) else "1"
        ) == "1",
        "revision": settings.get("enrich_config_revision", "initial"),
        "docs_enabled": settings.get("enrich_docs_enabled", "1") != "0",
        "voice_enabled": settings.get("enrich_voice_enabled", "1") != "0",
        "images_enabled": settings.get("enrich_images_enabled", "1") != "0",
        "prefer_local_whisper": settings.get("enrich_prefer_local_whisper", "0") == "1",
        "api_base": api_base,
        "api_key_set": bool(raw_key),
        "api_key_masked": mask_api_key(raw_key),
        "voice_model": settings.get("enrich_voice_model", DEFAULT_VOICE_MODEL).strip() or DEFAULT_VOICE_MODEL,
        "vision_model": settings.get("enrich_vision_model", DEFAULT_VISION_MODEL).strip() or DEFAULT_VISION_MODEL,
        "local_whisper_available": is_local_whisper_available(),
    }
    if include_secret:
        cfg["api_key"] = raw_key
    return cfg


def write_enrich_config(db: VaultDB, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist Media Enrichment settings locally (never synced to shared cloud folders)."""
    bool_map = {
        "local_only": "enrich_local_only",
        "docs_enabled": "enrich_docs_enabled",
        "voice_enabled": "enrich_voice_enabled",
        "images_enabled": "enrich_images_enabled",
        "prefer_local_whisper": "enrich_prefer_local_whisper",
    }
    for name in (*bool_map, "clear_api_key"):
        if name in payload and not isinstance(payload[name], bool):
            raise ValueError(f"{name} must be a boolean.")
    updates = {
        key: "1" if payload[field_name] else "0"
        for field_name, key in bool_map.items() if field_name in payload
    }
    for field_name in ("voice_model", "vision_model"):
        if value := str(payload.get(field_name) or "").strip():
            updates[f"enrich_{field_name}"] = value[:120]

    # Serialize the origin comparison with the write so two settings requests cannot
    # accidentally preserve the other provider's key. Commit all settings together.
    with _CONFIG_WRITE_LOCK:
        settings = db.get_all_settings()
        if ("expected_revision" in payload
                and payload["expected_revision"] != settings.get("enrich_config_revision", "initial")):
            raise RuntimeError("Media settings changed. Reload and review them before continuing.")
        if "api_base" in payload:
            base = (str(payload.get("api_base") or "").strip() or DEFAULT_API_BASE).rstrip("/")
            new_origin = _provider_origin(base)
            current, _ = _saved_provider(settings)
            try:
                old_origin = _provider_origin(current)
            except ValueError:
                old_origin = None  # Permit replacing invalid settings from older releases.
            if old_origin != new_origin:
                updates["enrich_api_key"] = ""
            updates["enrich_api_base"] = base

        key = payload.get("api_key", "")
        if payload.get("clear_api_key") or key is None:
            updates["enrich_api_key"] = ""
        elif isinstance(key, str) and key.strip() and "…" not in key and "••••" not in key:
            updates["enrich_api_key"] = key.strip()

        if any(settings.get(name) != value for name, value in updates.items()):
            # An opaque revision detects changes even when two masked keys look identical.
            updates["enrich_config_revision"] = uuid.uuid4().hex
            db.set_settings(updates)
        return read_enrich_config(db, include_secret=False)


def enrich_single_media(
    db: VaultDB,
    media_row: dict[str, Any],
    config: dict[str, Any],
    *,
    force: bool = False,
    on_start: Optional[Callable[[str], None]] = None,
    require_current_provider: bool = False,
    cancelled: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Recheck the current chat selection for each queued file, including forced retries."""
    sha = str(media_row.get("sha256") or "")
    if not sha:
        return {"action": "skipped", "reason": "missing_sha"}

    if cancelled and cancelled():
        return {"action": "skipped", "reason": "cancelled"}
    if require_current_provider and config != read_enrich_config(db, include_secret=True):
        return {"action": "skipped", "reason": "provider_changed"}
    if not db.is_media_in_sync_scope(sha):
        return {"action": "skipped", "reason": "out_of_scope"}

    if not force:
        existing = db.get_media_enrichment(sha)
        if existing and (existing.get("status") or "").lower() == "completed":
            return {"action": "skipped_cached", "record": existing}

    kind = media_row.get("kind") or classify_enrichment_kind(
        media_row.get("ext") or "",
        media_row.get("mime_type") or "",
        media_row.get("original_name") or "",
    )
    if not kind:
        return {"action": "skipped", "reason": "unsupported_kind"}

    # Bind the file to the approved digest, even when passed a stale queue entry.
    registered = db.get_media(sha)
    if not registered or registered["rel_path"] != media_row.get("rel_path"):
        return {"action": "skipped", "reason": "stale_media"}
    if on_start:
        on_start(str(registered.get("original_name") or sha[:12]))

    api_base = str(config.get("api_base") or DEFAULT_API_BASE)
    api_key = str(config.get("api_key") or "")

    def check_before_upload() -> None:
        # Reading and encoding a large file can take time. Recheck at dispatch,
        # without holding the database lock across any network operation.
        if not db.is_media_in_sync_scope(sha):
            raise _ScopeRevoked
        if require_current_provider and config != read_enrich_config(db, include_secret=True):
            raise _ProviderChanged
        if cancelled and cancelled():
            raise _Cancelled

    blob_path = db.media_store.resolve_rel_path(registered["rel_path"])
    if not blob_path:
        rec = db.upsert_media_enrichment(
            sha,
            kind=kind,
            status="error",
            error="Local media file missing on disk.",
        )
        return {"action": "error", "record": rec}

    can_call_api = not config.get("local_only") and (bool(api_key) or is_local_api_base(api_base))

    try:
        if kind == "document":
            if not config.get("docs_enabled", True):
                return {"action": "skipped_disabled"}
            extracted = extract_document_text(
                blob_path,
                expected_sha256=sha,
                ext=str(media_row.get("ext") or ""),
                mime_type=str(media_row.get("mime_type") or ""),
            )
            rec = db.upsert_media_enrichment(
                sha,
                kind="document",
                status="completed",
                summary=extracted[:240],
                extracted_text=extracted,
                provider="offline",
                model="stdlib",
                error="",
            )
            return {"action": "enriched", "record": rec}

        if kind == "voice":
            if not config.get("voice_enabled", True):
                return {"action": "skipped_disabled"}
            use_local = is_local_whisper_available() and (
                bool(config.get("prefer_local_whisper")) or not can_call_api
            )
            if use_local:
                transcript, provider, model_used = transcribe_voice_local(blob_path, expected_sha256=sha)
            elif can_call_api:
                transcript, provider, model_used = transcribe_voice_api(
                    blob_path,
                    api_base=api_base,
                    api_key=api_key,
                    before_upload=check_before_upload,
                    expected_sha256=sha,
                    model=str(config.get("voice_model") or DEFAULT_VOICE_MODEL),
                    mime_type=str(media_row.get("mime_type") or ""),
                )
            else:
                return {"action": "skipped_unconfigured"}

            rec = db.upsert_media_enrichment(
                sha,
                kind="voice",
                status="completed",
                summary=transcript[:240],
                transcript=transcript,
                provider=provider,
                model=model_used,
                error="",
            )
            return {"action": "enriched", "record": rec}

        if kind == "image":
            if not config.get("images_enabled", True):
                return {"action": "skipped_disabled"}
            if not can_call_api:
                return {"action": "skipped_unconfigured"}
            summary, provider, model_used = describe_image_api(
                blob_path,
                api_base=api_base,
                api_key=api_key,
                before_upload=check_before_upload,
                expected_sha256=sha,
                model=str(config.get("vision_model") or DEFAULT_VISION_MODEL),
                mime_type=str(media_row.get("mime_type") or ""),
            )
            rec = db.upsert_media_enrichment(
                sha,
                kind="image",
                status="completed",
                summary=summary,
                provider=provider,
                model=model_used,
                error="",
            )
            return {"action": "enriched", "record": rec}

        return {"action": "skipped", "reason": "unsupported_kind"}
    except _ScopeRevoked:
        return {"action": "skipped", "reason": "out_of_scope"}
    except _ProviderChanged:
        return {"action": "skipped", "reason": "provider_changed"}
    except _Cancelled:
        return {"action": "skipped", "reason": "cancelled"}
    except Exception as exc:
        rec = db.upsert_media_enrichment(
            sha,
            kind=kind,
            status="error",
            error=str(exc)[:300],
        )
        return {"action": "error", "record": rec}


@dataclass
class EnrichJobState:
    status: str = "idle"  # idle | running | completed | cancelled | error
    total: int = 0
    processed: int = 0
    enriched: int = 0
    skipped: int = 0
    unconfigured: int = 0
    failed: int = 0
    current_file: str = ""
    message: str = "Ready — offline document extraction works immediately; add an optional API key for voice notes & photos."
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    logs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        pct = (self.processed / self.total * 100.0) if self.total > 0 else (100.0 if self.status == "completed" else 0.0)
        return {
            "status": self.status,
            "percent": round(min(100.0, max(0.0, pct)), 1),
            "total": self.total,
            "processed": self.processed,
            "enriched": self.enriched,
            "skipped": self.skipped,
            "unconfigured": self.unconfigured,
            "failed": self.failed,
            "current_file": self.current_file,
            "message": self.message,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "logs": self.logs[-20:],
        }


class MediaEnrichmentManager:
    """Background SHA-256-cached media enrichment orchestrator with Work-Chats-Only privacy."""

    def __init__(
        self,
        db: VaultDB,
        on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.db = db
        self.on_complete = on_complete
        self._lock = threading.RLock()
        self._state = EnrichJobState()
        self.worker: threading.Thread | None = None
        self._cancel_event = threading.Event()

    def get_config(self) -> dict[str, Any]:
        return read_enrich_config(self.db, include_secret=False)

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        return write_enrich_config(self.db, payload)

    def get_status(self) -> dict[str, Any]:
        allowed_ids = self.db.get_effective_sync_chat_ids()
        counts = self.db.get_enrichment_counts(allowed_chat_ids=allowed_ids)
        cfg = self.get_config()
        with self._lock:
            out = self._state.to_dict()
        out["counts"] = counts
        out["work_only_enforced"] = allowed_ids is not None
        out["local_whisper_available"] = cfg["local_whisper_available"]
        out["config"] = cfg
        return out

    def start(
        self,
        *,
        force: bool = False,
        kinds: Optional[Iterable[str]] = None,
        config_updates: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if not isinstance(force, bool):
            raise ValueError("force must be a boolean.")
        kind_filter = {str(k).strip().lower() for k in kinds} if kinds is not None else None
        if kind_filter and not kind_filter.issubset({"voice", "image", "document"}):
            raise ValueError("Unknown media kind.")
        with self._lock:
            if self._state.status == "running":
                raise RuntimeError("Media enrichment is already running.")

            # A browser submits the reviewed form and starts the job together.
            # Never read a newer tab's provider or key when the thread wakes up.
            with _CONFIG_WRITE_LOCK:
                if config_updates is not None:
                    if not isinstance(config_updates, dict) or "expected_revision" not in config_updates:
                        raise ValueError("Review the saved media settings before starting.")
                    self.update_config(config_updates)
                approved = read_enrich_config(self.db, include_secret=True)

            allowed_ids = self.db.get_effective_sync_chat_ids()
            all_items = self.db.list_enrichable_media(allowed_chat_ids=allowed_ids)
            queue = [
                item
                for item in all_items
                if (kind_filter is None or item["kind"] in kind_filter)
                and (force or (item.get("enrich_status") or "").lower() != "completed")
            ]

            self._cancel_event.clear()
            self._state = EnrichJobState(
                status="running",
                total=len(queue),
                processed=0,
                enriched=0,
                skipped=0,
                unconfigured=0,
                failed=0,
                message=(
                    f"Enriching {len(queue)} pending media file(s)..."
                    if queue
                    else "All eligible media files are already enriched."
                ),
                started_at=time.time(),
            )

            t = threading.Thread(
                target=self._run_worker,
                args=(queue, force, approved),
                daemon=True,
            )
            self.worker = t
            t.start()
            return self.get_status()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_event.set()
            if self._state.status == "running":
                self._state.message = "Cancelling media enrichment..."
        return self.get_status()

    def _show_current_file(self, fname: str) -> None:
        with self._lock:
            self._state.current_file = fname
            self._state.message = f"Processing {self._state.processed + 1}/{self._state.total}: {fname}"

    def _run_worker(
        self, queue: list[dict[str, Any]], force: bool, config: Optional[dict[str, Any]] = None,
    ) -> None:
        try:
            if config is None:
                config = read_enrich_config(self.db, include_secret=True)
            excluded = 0
            provider_changed = 0
            for item in queue:
                if self._cancel_event.is_set():
                    break

                fname = str(item.get("original_name") or item.get("sha256", "")[:12])
                res = enrich_single_media(
                    self.db, item, config, force=force, on_start=self._show_current_file,
                    require_current_provider=True, cancelled=self._cancel_event.is_set,
                )
                act = res.get("action")
                with self._lock:
                    self._state.processed += 1
                    if act == "enriched":
                        self._state.enriched += 1
                        self._state.logs.append(f"Enriched {item['kind']}: {fname}")
                    elif act == "skipped_unconfigured":
                        self._state.unconfigured += 1
                    elif act == "error":
                        self._state.failed += 1
                        err_txt = (res.get("record") or {}).get("error") or "unknown error"
                        self._state.logs.append(f"Failed {fname}: {err_txt}")
                    else:
                        self._state.skipped += 1
                        if res.get("reason") == "out_of_scope":
                            excluded += 1
                            self._state.current_file = ""
                            self._state.message = "Skipping files outside the current chat selection."
                        elif res.get("reason") == "provider_changed":
                            provider_changed += 1

            summary_parts = [f"Enriched {self._state.enriched} file(s)"]
            if excluded:
                summary_parts.append(f"{excluded} skipped after chat selection changed")
            if provider_changed:
                summary_parts.append(f"{provider_changed} skipped after media settings changed")
            if self._state.unconfigured:
                reason = "unavailable in local-only mode" if config.get("local_only") else "need a configured provider"
                summary_parts.append(f"{self._state.unconfigured} voice/photo file(s) {reason}")
            if self._state.failed:
                summary_parts.append(f"{self._state.failed} failed")
            if self._state.total == 0:
                final_msg = "All eligible media files are already enriched."
            else:
                final_msg = " · ".join(summary_parts) + "."

            with self._lock:
                self._state.current_file = ""
                self._state.finished_at = time.time()
                if self._cancel_event.is_set():
                    self._state.status = "cancelled"
                    self._state.message = (
                        f"Cancelled after {self._state.processed}/{self._state.total} "
                        f"({self._state.enriched} enriched)."
                    )
                    return
                self._state.status = "completed"
                self._state.message = final_msg
                done_snap = self._state.to_dict()

            if self.on_complete and done_snap["enriched"] > 0:
                try:
                    self.on_complete(done_snap)
                except Exception:
                    pass
        except Exception as exc:
            with self._lock:
                self._state.status = "error"
                self._state.current_file = ""
                self._state.finished_at = time.time()
                self._state.message = f"Media enrichment error: {exc}"


__all__ = [
    "DEFAULT_API_BASE",
    "DEFAULT_VISION_MODEL",
    "DEFAULT_VOICE_MODEL",
    "MAX_DOC_CHARS",
    "MediaEnrichmentManager",
    "describe_image_api",
    "enrich_single_media",
    "extract_document_text",
    "format_media_ai_text",
    "is_local_api_base",
    "is_local_whisper_available",
    "mask_api_key",
    "read_enrich_config",
    "transcribe_voice_api",
    "transcribe_voice_local",
    "write_enrich_config",
]
