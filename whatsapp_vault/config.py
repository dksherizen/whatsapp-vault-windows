"""Configuration and platform paths for WhatsApp Vault."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


def default_data_dir() -> Path:
    """Return platform-appropriate default directory for the local vault."""
    env_dir = os.environ.get("WHATSAPP_VAULT_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE")
        if local_app:
            return Path(local_app) / "WhatsAppVault-Beta2"
    return Path.home() / ".whatsapp-vault"


@dataclass
class VaultConfig:
    data_dir: Path
    host: str = "127.0.0.1"
    port: int = 0
    open_browser: bool = True

    @property
    def db_path(self) -> Path:
        return self.data_dir / "vault.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def usb_staging_dir(self) -> Path:
        return self.data_dir / "usb_staging"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.usb_staging_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
