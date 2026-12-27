"""WhatsApp Vault — Local WhatsApp backup app."""

from __future__ import annotations

from importlib import metadata
from pathlib import Path


def _load_version() -> str:
    version_file = Path(__file__).resolve().parent.parent / "version.txt"
    if version_file.is_file():
        val = version_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    try:
        return metadata.version("whatsapp-vault")
    except metadata.PackageNotFoundError:
        return "1.11.2"


__version__ = _load_version()
__all__ = ["__version__"]
