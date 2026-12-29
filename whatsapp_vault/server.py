"""Secure local HTTP server (127.0.0.1 only) powering the WhatsApp Vault desktop UI."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import math
import re
import threading
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from . import compact_archive, legacy_csv, reader
from .apple_backups import discover_apple_backups
from .ai_archive import build_ai_archive, create_ai_folder, get_ai_archive_status
from .ai_skills import build_skill_download, list_ai_skills
from .cloud_sync import (
    get_cloud_sync_status, refresh_shared_archive, sync_with_shared_folder, validate_sync_folder,
)
from .config import VaultConfig
from .db import VaultDB
from .export_parser import import_whatsapp_txt, import_whatsapp_zip
from .exporter import export_csv, export_html, export_json, export_zip_bundle
from .ios_importer import (
    ImportReport,
    import_chatstorage_sqlite,
    import_itunes_backup_folder,
    preview_ios_chats,
)
from .media import MediaStore
from .media_enrich import MediaEnrichmentManager
from .media_selection import MediaPlan, parse_selection, plan_selected_media
from .original_sources import discover_original_sources, require_original_source
from .verify_bundle import verify_bundle
from .usb_sync import USBSyncManager, _read_backup_device_meta, detect_usb_devices
from .usb_automation import UsbAutomation
from .updates import Updates

WEB_DIR = Path(__file__).resolve().parent / "web"

STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


def _selection_key(source: Path) -> str:
    """Bind saved choices to this local source and device, never to chat titles."""
    folder = source.expanduser().resolve()
    device, _ = _read_backup_device_meta(folder)
    identity = json.dumps([os.path.normcase(str(folder)), device.casefold()])
    return "backup_selection." + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _remember_selection(db: VaultDB, source: Path, body: dict[str, Any], jids: list[str] | None) -> None:
    if "remember_selection" in body and jids:
        value = json.dumps(sorted(set(jids))) if body["remember_selection"] is True else ""
        db.set_setting(_selection_key(source), value)


class VaultApp:
    """Shared application state bound to the local HTTP server."""

    def __init__(self, config: VaultConfig, *, token: Optional[str] = None) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.media_store = MediaStore(self.config.media_dir)
        self.db = VaultDB(self.config.db_path, media_store=self.media_store)
        self.token = token or secrets.token_urlsafe(24)
        from .vault_merge import MergeSession
        self.merge = MergeSession()
        self.space_scan = threading.Lock()
        self.sync_lock = threading.RLock()
        # Immutable snapshots let the desktop poll even during a bulk SQLite write.
        self.folder_progress = {"state": "idle", "run": ""}
        self.saved_import = None
        # Media reviews never cache a backup password.
        self.pending_media: MediaPlan | None = None
        self.ai_archive_dir = self.config.data_dir / "ai-archive"
        self._snapshot_root = self.config.data_dir.resolve() / "AI Folders"
        self.latest_ai_snapshot: tuple[Path, int, int] | None = None
        self.usb_manager = USBSyncManager(
            self.db,
            self.config.usb_staging_dir,
            on_import_complete=self._post_usb_import,
        )
        self.enrich_manager = MediaEnrichmentManager(
            self.db,
            on_complete=self._post_enrich_hooks,
        )
        self.usb_auto = UsbAutomation(self.usb_manager)
        self.updates = Updates(self.db)
        self.request_lock = threading.Lock()
        self.active_posts = 0
        self.moving_storage = False
        self.desktop_attached = False

    def begin_update(self, version):
        with self.request_lock, self.usb_auto.lock:
            if self.active_posts or self.updates.installing:
                raise RuntimeError("Wait for other Vault operations to finish before updating.")
            self.usb_manager._check_idle()
            worker = self.enrich_manager.worker
            if worker and worker.is_alive():
                raise RuntimeError("Wait for the AI Media Reader to finish before updating.")
            self.updates.install(version)
            self.usb_auto.stop.set()

    def _post_enrich_hooks(self, _summary: Optional[dict[str, Any]] = None) -> None:
        with self.sync_lock:
            return self._refresh_after_enrich()

    def _refresh_after_enrich(self) -> None:
        """Refresh the AI archives after media enrichment completes."""
        ai_on = self.db.get_setting("ai_archive_enabled", "1") != "0"
        if not ai_on:
            return
        try:
            build_ai_archive(self.db, self.ai_archive_dir, full_rebuild=False, automatic=True)
        except Exception:
            pass
        sync_folder = self.db.get_setting("sync_folder", "").strip()
        if sync_folder and Path(sync_folder).is_dir():
            try:
                refresh_shared_archive(self.db, Path(sync_folder), enabled=True)
            except Exception:
                pass

    def _post_import_hooks(self, _report: Optional[ImportReport] = None) -> dict[str, Any]:
        with self.sync_lock:
            return self._refresh_after_import()

    def _post_usb_import(self, _report: ImportReport) -> dict[str, Any]:
        with self.sync_lock:
            return self._refresh_after_import(usb=True)

    def sync_folder(self, folder: Path, *, refresh_ai_archive: bool):
        """Run under sync_lock. A completed local pass says nothing about provider delivery."""
        start = time.monotonic()
        run = secrets.token_hex(8)

        def progress(stage, done, total):
            self.folder_progress = dict(state="running", run=run, stage=stage, done=done,
                                        total=total, start=start)

        progress("Checking the shared folder", 0, 0)
        try:
            if not self.db.get_setting("sync_v2_id") and not folder.is_dir():
                raise RuntimeError("Shared folder unavailable. Reconnect it and sync again.")
            report = sync_with_shared_folder(
                self.db, folder, refresh_ai_archive=refresh_ai_archive, progress=progress
            )
        except Exception:
            self.folder_progress = dict(state="failed", run=run, elapsed=int(time.monotonic() - start))
            raise
        pending = report.bundles_pending or report.messages_deferred or report.ai_cleanup_pending
        self.folder_progress = dict(state="pending" if pending else "complete", run=run,
                                    elapsed=int(time.monotonic() - start), report=report.to_dict())
        return report

    def backup_storage(self):
        def free(path):
            try:
                return shutil.disk_usage(path).free
            except OSError:
                return None
        external = self.db.external
        online = external.connected()
        binding = external.binding or {}
        if binding and online:
            self.usb_manager.storage_changed()
        root = external.last if binding else self.config.data_dir
        return dict(staging=str(root / "usb_staging"), vault=str(self.config.data_dir),
                    free_bytes=free(root) if online else None, media=str(root / "media"),
                    local_free=free(self.config.data_dir) if binding else None,
                    external=bool(binding), offline=not online, progress=external.progress,
                    copied_bytes=binding.get("size", 0),
                    cleanup=binding["id"] if online and binding.get("receipt") else "")

    def change_storage(self, body):
        if not self.sync_lock.acquire(blocking=False):
            raise RuntimeError("Wait for folder sync to finish.")
        try:
            worker = self.enrich_manager.worker
            if worker and worker.is_alive():
                raise RuntimeError("Wait for media processing to finish.")
            with self.usb_manager.previous_import_session():
                result = self.db.external.run(body)
                if body.get("action") == "copy":
                    self.pending_media = None
                    self.usb_manager.storage_changed()
                return result
        finally:
            self.sync_lock.release()

    def sync_snapshot(self):
        snapshot = self.folder_progress.copy()
        if snapshot["state"] == "running":
            snapshot["elapsed"] = int(time.monotonic() - snapshot.pop("start"))
        saved = self.saved_import
        if saved:
            snapshot["saved_import"] = dict(saved, elapsed=int(time.monotonic() - saved["start"]))
        return snapshot

    def import_apple_folder(self, target, **options):
        """Called under sync_lock. Keep external imports separate from the USB log."""
        start = time.monotonic()

        def update(stage, done=0, total=0):
            self.saved_import = dict(start=start, stage=stage, done=done, total=total)

        update("Opening Apple backup")
        try:
            report = import_itunes_backup_folder(
                self.db, target, **options,
                progress_callback=lambda n, total, media: update(
                    f"Importing messages · {media:,} media added", n, total))
            update("Updating archive and saved folder")
            return report
        except Exception:
            self.saved_import = None
            raise

    def auto_sync(self) -> dict[str, Any]:
        """One desktop timer pass. Never queue behind an import or pair a folder."""
        if not self.db.external.connected():
            return {"state": "offline"}
        if not self.sync_lock.acquire(blocking=False):
            return {"state": "busy"}
        try:
            folder = self.db.get_setting("sync_folder", "").strip()
            if not folder or not self.db.get_setting("sync_v2_id"):
                return {"state": "local"}
            try:
                self.usb_manager._check_idle()
            except RuntimeError:
                return {"state": "busy"}
            if self.db.get_sync_filter()["needs_review"]:
                return {"state": "review"}
            if self.db.get_setting("upload_paused") == "1":
                return {"state": "paused"}
            report = self.sync_folder(Path(folder), refresh_ai_archive=False)
            pending = report.bundles_pending or report.messages_deferred or report.ai_cleanup_pending
            state = "pending" if pending else "checked"
            if self.db.get_setting("ai_archive_enabled", "1") != "0" and (
                report.bundles_pulled or report.messages_pulled or self.db.get_setting("auto_index_retry") == "1"
            ):
                try:
                    self._incoming_archive()
                    self.db.set_setting("auto_index_retry", "0")
                except Exception:
                    self.db.set_setting("auto_index_retry", "1")
                    state = "index"
            return {"state": state, "report": report.to_dict(),
                    "conflicts": self.db.sync_conflict_count()}
        finally:
            self.sync_lock.release()

    def _incoming_archive(self):
        # Keep the shared pass visible until incoming messages are indexed locally.
        saved = self.folder_progress
        start = time.monotonic() - saved.get("elapsed", 0)

        def update(stage, done=0, total=0):
            self.folder_progress = dict(state="running", run=saved["run"], start=start,
                                        stage=stage, done=done, total=total)

        update("Updating local AI archive")
        try:
            return build_ai_archive(self.db, self.ai_archive_dir, full_rebuild=False, automatic=True,
                                    progress=update, file_progress=lambda n, total: update(
                                        "Saving local AI archive files", n, total))
        except Exception:
            saved = dict(saved, state="pending", index_pending=True)
            raise
        finally:
            self.folder_progress = dict(saved, elapsed=int(time.monotonic() - start))

    def _archive_files(self, done, total):
        self.usb_manager._phase("archiving", f"Saving local AI archive files: {done:,} of {total:,}",
                                100 * done / total)

    def _refresh_after_import(self, *, usb: bool = False) -> dict[str, Any]:
        """Refresh the AI archive and push to the shared folder when configured."""
        out: dict[str, Any] = {}
        ai_on = self.db.get_setting("ai_archive_enabled", "1") != "0"
        if ai_on:
            try:
                if usb:
                    self.usb_manager._phase("archiving", "Updating the local AI archive with imported chats…")
                files = self._archive_files if usb else None
                if not usb and self.saved_import:
                    def files(done, total):
                        self.saved_import = dict(self.saved_import, stage="Saving local AI archive files",
                                                 done=done, total=total)
                rep = build_ai_archive(
                    self.db, self.ai_archive_dir, full_rebuild=False, automatic=True,
                    progress=(lambda text: self.usb_manager._phase("archiving", text)) if usb else None,
                    file_progress=files,
                )
                out["ai_archive"] = rep.to_dict()
            except Exception as exc:
                out["ai_archive_error"] = str(exc)

        sync_folder = self.db.get_setting("sync_folder", "").strip()
        if sync_folder:
            sf_path = Path(sync_folder).expanduser()
            if self.db.get_setting("sync_v2_id") or (sf_path.exists() and sf_path.is_dir()):
                try:
                    if usb:
                        self.usb_manager._phase("syncing", "Syncing the shared folder using your saved privacy settings…")
                    creport = self.sync_folder(sf_path, refresh_ai_archive=ai_on)
                    out["cloud_sync"] = creport.to_dict()
                    if ai_on and self.db.get_setting("sync_v2_id") and (creport.bundles_pulled or creport.messages_pulled):
                        try:
                            out["ai_archive"] = self._incoming_archive().to_dict()
                        except Exception as exc:
                            out["ai_archive_error"] = str(exc)
                except Exception as exc:
                    out["cloud_sync_error"] = str(exc)
            else:
                out["cloud_sync_error"] = "Shared folder unavailable. Reconnect and sync again."
        if usb and self.db.get_setting(compact_archive.FOLDER_KEY):
            self.usb_manager._phase("syncing", "Updating changed files in the compact text archive…")
        out.update(compact_archive.refresh(self.db))
        return out

    def select_media(self, body: dict[str, Any], *, confirm: bool) -> dict[str, Any]:
        """Called with sync_lock held. Accept only an exact, recent server-side review."""
        if "originals_path" in body or "originals_password" in body:
            path = body.get("path")
            if not isinstance(path, str) or not path or not isinstance(body.get("originals_path"), str):
                raise ValueError("Choose a saved iPhone chat list and a local originals backup.")
            if body.get("originals_password") is not None and not isinstance(body["originals_password"], str):
                raise ValueError("Invalid password for the local originals backup.")
            with self.usb_manager.local_originals_session(path) as device:
                originals = require_original_source(self.usb_manager.staging_root, device, body["originals_path"])
                return self._review_media(body, confirm=confirm, originals=originals)
        return self._review_media(body, confirm=confirm)

    def _review_media(
        self, body: dict[str, Any], *, confirm: bool, originals: Path | None = None,
    ) -> dict[str, Any]:
        fields = {"path", "selected_chat_jids", "media_types", "backup_password"}
        if originals is not None:
            fields.update({"originals_path", "originals_password"})
        if confirm:
            fields.update({"plan_token", "remember_selection", "expected_filter"})
        if body.keys() - fields:
            raise ValueError("Unexpected attachment selection options.")
        folder, jids, kinds = parse_selection(body)
        password = body.get("backup_password") or None
        originals_password = body.get("originals_password") or None
        usb = self.usb_manager.is_pick_chats_path(folder)
        if usb and originals is None:
            self.usb_manager.selected_media_device(folder)
        if not confirm:
            self.pending_media = None
            plan = plan_selected_media(
                folder, jids, kinds, usb=usb, password=password, db=self.db,
                originals_dir=originals, originals_password=originals_password,
            )
            self.pending_media = plan
            return plan.summary(self.db.db_path.parent)

        plan = self.pending_media
        token = body.get("plan_token")
        if (not plan or not isinstance(token, str) or not token.isascii()
                or not hmac.compare_digest(token, plan.token)
                or (folder, jids, kinds, usb) != (plan.folder, plan.jids, plan.kinds, plan.usb)
                or originals != (plan.originals.folder if plan.originals else None)
                or time.monotonic() - plan.created > 15 * 60):
            raise RuntimeError("Attachment selection changed or expired. Check attachments again.")
        self.pending_media = None
        if not plan.sizes:
            raise ValueError("No matching attachments. Choose other types or import text only.")
        if plan.working_bytes > shutil.disk_usage(self.db.db_path.parent).free:
            raise ValueError("Free disk space or select fewer attachments before importing.")
        plan.check_source()
        remember = body.get("remember_selection")
        if remember is not None and not isinstance(remember, bool):
            raise ValueError("Invalid remember selection option.")

        def check_privacy() -> None:
            if plan.privacy != (self.db.get_sync_filter(), self.db.get_setting("sync_folder", "")):
                raise RuntimeError("Privacy settings changed. Review your selection and try again.")

        check_privacy()

        def import_reviewed(source: Path) -> tuple[ImportReport, dict[str, Any]]:
            with self.sync_lock:
                if plan.requires_usb:
                    # The phone can take minutes or hours to finish. Never publish
                    # under a different selection or to a different shared drive.
                    check_privacy()
                    plan.check_source()
                report = import_itunes_backup_folder(
                    self.db, source, source="ios_usb" if usb else "itunes_backup",
                    include_jids=sorted(jids), backup_password=password, selected_media=plan.selected,
                    originals_dir=originals, originals_password=originals_password,
                    original_checks=plan.originals.checks if plan.originals else None,
                )
                if plan.originals:
                    report.detail += " Used the saved chat list and local originals. No USB transfer was started."
                if remember is not None:
                    _remember_selection(self.db, folder, {"remember_selection": remember}, sorted(jids))
                return report, self._post_import_hooks(report)

        if plan.requires_usb:
            def on_ready(source: Path) -> ImportReport:
                report, hooks = import_reviewed(source)
                if hooks.get("ai_archive_error") or hooks.get("cloud_sync_error") or hooks.get("compact_error"):
                    report.detail += " Import saved locally. Check AI & Sync for updates that need retrying."
                return report

            state = self.usb_manager.start_selected_media(
                path=str(folder), file_ids=set(plan.sizes), backup_password=password, on_ready=on_ready,
            )
            return {"usb": state}
        report, hooks = import_reviewed(folder)
        return {"report": report.to_dict(), "hooks": hooks, "sync_filter": self.db.get_sync_filter()}

    def active_ai_archive_dir(self) -> Path:
        if self.db.get_setting("sync_v2_id"):
            return self.ai_archive_dir
        sync_folder = self.db.get_setting("sync_folder", "").strip()
        if sync_folder:
            return validate_sync_folder(self.db, Path(sync_folder)) / "ai-archive"
        return self.ai_archive_dir

    def snapshot_identity(self, folder: Path) -> tuple[Path, int, int]:
        """Only accept a real, direct child of the local snapshot directory."""
        if folder.parent != self._snapshot_root or folder.name == "..":
            raise ValueError("Unexpected AI folder location.")
        for path in (self._snapshot_root, folder):
            info = path.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or path.resolve(strict=True) != path):
                raise ValueError("The AI folder must not redirect elsewhere.")
        return folder, info.st_dev, info.st_ino

    def resolve_allowed_folder(self, target_key: str, *, expected_path: str | None = None) -> Path:
        """Strictly resolve one of the known vault directories — never arbitrary paths."""
        key = str(target_key or "").strip().lower()
        if key == "data_dir":
            target = self.config.data_dir
            target.mkdir(parents=True, exist_ok=True)
            return target.resolve()
        if key == "ai_snapshot":
            if not isinstance(expected_path, str) or not expected_path:
                raise ValueError("Specify the AI folder displayed after creation.")
            latest = self.latest_ai_snapshot
            if latest is None or expected_path != str(latest[0]) or self.snapshot_identity(latest[0]) != latest:
                raise RuntimeError("The AI folder has changed. Create a new folder before opening it.")
            return latest[0]
        if key == "readable_chats":
            from .cloud_sync import readable_archive_path, readable_indexes_present
            if not self.db.get_setting("sync_v2_id"):
                raise ValueError("Choose a Vault folder first.")
            root = validate_sync_folder(self.db, Path(self.db.get_setting("sync_folder")))
            target = readable_archive_path(self.db, root)
            if self.db.get_sync_filter()["needs_review"]:
                raise ValueError("Review privacy settings before opening readable chats.")
            if self.db.get_setting("readable_pending") == "1" or not readable_indexes_present(target):
                raise ValueError("Readable chats are updating. Wait for folder sync to finish or choose Sync now.")
            return target
        if key == "ai_archive":
            target = self.active_ai_archive_dir()
            if not target.parent.is_dir():
                raise FileNotFoundError("Reconnect the shared folder first.")
            target.mkdir(parents=True, exist_ok=True)
            return target.resolve()
        if key == "media":
            target = self.media_store.root
            target.mkdir(parents=True, exist_ok=True)
            return target.resolve()
        if key == "usb_staging":
            target = self.usb_manager.staging_root
            target.mkdir(parents=True, exist_ok=True)
            return target.resolve()
        if key == "cloud_sync_dir":
            sync_folder = self.db.get_setting("sync_folder", "").strip()
            if not sync_folder:
                raise ValueError("Cloud sync folder is not configured yet.")
            target = Path(sync_folder).expanduser().resolve()
            if not target.is_dir():
                raise FileNotFoundError(f"Cloud sync folder not found: {target}")
            return target
        if key == "compact_archive":
            target = compact_archive.validate_folder(self.db, self.db.get_setting(compact_archive.FOLDER_KEY))
            if not target.is_dir():
                raise FileNotFoundError("Reconnect the compact archive folder.")
            return target
        raise ValueError(
            f"Unknown folder target '{target_key}'. Allowed targets: data_dir, ai_archive, readable_chats, ai_snapshot, media, usb_staging, cloud_sync_dir."
        )

    def open_allowed_folder(self, target_key: str, *, expected_path: str | None = None) -> dict[str, Any]:
        target = self.resolve_allowed_folder(target_key, expected_path=expected_path)
        opened = False
        suppress = bool(
            os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("WHATSAPP_VAULT_NO_OS_OPEN") == "1"
        )
        if not suppress:
            try:
                if sys.platform == "win32":
                    os.startfile(str(target))  # type: ignore[attr-defined]
                    opened = True
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(target)])
                    opened = True
                else:
                    subprocess.Popen(
                        ["xdg-open", str(target)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    opened = True
            except OSError:
                opened = False
        return {"ok": True, "target": target_key, "path": str(target), "opened": opened}

    def close(self) -> None:
        self.usb_auto.stop.set()
        self.updates.cleanup()
        self.db.close()


class VaultHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, app: VaultApp, host: str = "127.0.0.1", port: int = 0) -> None:
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("WhatsApp Vault only binds to 127.0.0.1 for local security.")
        self.app = app
        super().__init__((host, port), VaultRequestHandler)

    @property
    def bound_port(self) -> int:
        return int(self.server_address[1])

    @property
    def launch_url(self) -> str:
        return f"http://127.0.0.1:{self.bound_port}/?token={self.app.token}"


class VaultRequestHandler(BaseHTTPRequestHandler):
    server: VaultHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Quiet clean server output unless debugging
        return

    # ── Security Guards ───────────────────────────────────────────────────

    def _allowed_hosts(self) -> set[str]:
        port = self.server.bound_port
        return {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self._allowed_hosts()

    def _check_origin(self) -> bool:
        """Verify Origin or Referer on mutating requests to defeat CSRF/DNS rebinding."""
        origin = (self.headers.get("Origin") or "").strip()
        referer = (self.headers.get("Referer") or "").strip()
        allowed = self._allowed_hosts()
        if origin:
            parsed = urlparse(origin)
            return parsed.scheme == "http" and (parsed.netloc or "").lower() in allowed
        if referer:
            parsed = urlparse(referer)
            return parsed.scheme == "http" and (parsed.netloc or "").lower() in allowed
        # Allow direct local API clients that send X-Vault-Token explicitly without browser Origin
        hdr_tok = (self.headers.get("X-Vault-Token") or "").strip()
        return bool(hdr_tok and hmac.compare_digest(hdr_tok, self.server.app.token))

    def _is_authenticated(self) -> bool:
        expected = self.server.app.token
        hdr_tok = (self.headers.get("X-Vault-Token") or "").strip()
        if hdr_tok and hmac.compare_digest(hdr_tok, expected):
            return True
        cookie_hdr = self.headers.get("Cookie") or ""
        if cookie_hdr:
            jar = SimpleCookie()
            try:
                jar.load(cookie_hdr)
            except Exception:
                return False
            morsel = jar.get("wv_session")
            if morsel and hmac.compare_digest(morsel.value, expected):
                return True
        return False

    # ── Response Helpers ──────────────────────────────────────────────────

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP_HEADER)

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        try:
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The tab may close or reload while its last poll is in flight.
            # Sending a second error response on the same socket cannot work.
            self.close_connection = True

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        *,
        status: int = HTTPStatus.OK,
        filename: Optional[str] = None,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        if filename:
            safe_name = Path(filename).name.replace('"', "")
            self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 10 * 1024 * 1024:
            raise ValueError("JSON request payload too large")
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object")
        return parsed

    # ── GET Routing ───────────────────────────────────────────────────────

    def _optional_chat_id(self, qs: dict[str, list[str]]) -> Optional[int]:
        # A malformed single-chat request must never become a whole-vault export.
        if "chat_id" not in qs:
            return None
        values = qs["chat_id"]
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
            raise ValueError("Expected one chat ID.")
        cid = int(values[0])
        if not 0 < cid <= 2**63 - 1 or not self.server.app.db.get_chat(cid):
            raise FileNotFoundError("Chat not found.")
        return cid

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_host():
            self._send_json({"error": "Invalid Host header"}, status=HTTPStatus.FORBIDDEN)
            return

        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=True)

        # Launch token handshake -> HttpOnly SameSite=Strict cookie + redirect to /
        if path == "/" and "token" in qs:
            supplied = (qs["token"][0] or "").strip()
            if hmac.compare_digest(supplied, self.server.app.token):
                self.send_response(HTTPStatus.FOUND)
                self._send_security_headers()
                self.send_header(
                    "Set-Cookie",
                    f"wv_session={self.server.app.token}; HttpOnly; SameSite=Strict; Path=/",
                )
                self.send_header("Location", "/")
                self.end_headers()
                return
            self._send_json({"error": "Invalid launch token"}, status=HTTPStatus.UNAUTHORIZED)
            return

        if not self._is_authenticated():
            self._send_json(
                {"error": "Unauthorized — open WhatsApp Vault via its signed local launch URL."},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return

        try:
            # Static web assets
            if path in ("/", "/index.html"):
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                rel = unquote(path[len("/static/"):])
                self._serve_static(rel)
                return

            # Media streaming: /media/<sha256>
            if path.startswith("/media/"):
                sha = unquote(path[len("/media/"):]).strip()
                self._serve_media(sha, voice=qs.get("preview") == ["voice"])
                return

            # REST API GET endpoints
            if path == "/api/updates":
                self._send_json(self.server.app.updates.status())
                return
            if path == "/api/calendar":
                db = self.server.app.db
                if "day" in qs:
                    self._send_json(db.calendar_day(
                        qs["day"][0],
                        after=int(qs.get("after", ["0"])[0]),
                        media_only=qs.get("media_only", ["0"])[0] == "1",
                    ))
                else:
                    self._send_json(db.calendar_month(qs.get("month", [""])[0]))
                return
            if path == "/api/overview":
                self._handle_overview()
                return
            if path == "/api/chats":
                search = (qs.get("search") or [""])[0]
                kind = (qs.get("kind") or ["all"])[0]
                raw_limit = (qs.get("limit") or ["5000"])[0]
                if raw_limit == "all":
                    # The scrolling sidebar needs the full range, but only row summaries.
                    fields = ("id", "title", "last_message_preview", "last_message_ts", "is_group", "message_count")
                    chats = self.server.app.db.list_chats(search=search, kind=kind, limit=None)
                    chats = [{k: chat[k] for k in fields} for chat in chats]
                else:
                    try:
                        limit = int(raw_limit)
                    except ValueError:
                        limit = 5000
                    chats = self.server.app.db.list_chats(search=search, kind=kind, limit=limit)
                self._send_json({"chats": chats})
                return
            if path.startswith("/api/chats/") and path.endswith(("/messages", "/timeline")):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[2].isdigit():
                    cid = int(parts[2])
                    if not 0 < cid <= 2**63 - 1:
                        raise ValueError("Invalid chat ID.")
                    chat = self.server.app.db.get_chat(cid)
                    if not chat:
                        self._send_json({"error": "Chat not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    media_only = (qs.get("media_only") or ["0"])[0] in ("1", "true", "yes")
                    if parts[3] == "timeline":
                        date = float(qs["from"][0]) if "from" in qs else None
                        if date is not None and not math.isfinite(date):
                            raise ValueError("Invalid date.")
                        page = self.server.app.db.timeline_page(
                            cid, media_only=media_only, position=qs.get("position", ["latest"])[0],
                            anchor=int(qs["anchor"][0]) if "anchor" in qs else None,
                            date_from=date, limit=int(qs.get("limit", ["100"])[0]),
                            include_jumps=qs.get("jumps") == ["1"],
                        )
                        self._send_json({"chat": chat, **page})
                        return
                    mtype = (qs.get("type") or [""])[0]
                    limit = int((qs.get("limit") or ["500"])[0])
                    offset = int((qs.get("offset") or ["0"])[0])
                    msgs = self.server.app.db.get_chat_messages(
                        cid, media_only=media_only, message_type=mtype, limit=limit, offset=offset
                    )
                    self.server.app.db.display_senders(msgs)
                    self._send_json({"chat": chat, "messages": msgs})
                    return
            if path == "/api/search":
                q = (qs.get("q") or [""])[0]
                cid_opt = self._optional_chat_id(qs)
                media_only = (qs.get("media_only") or ["0"])[0] in ("1", "true", "yes")
                hits = self.server.app.db.search_messages(
                    q, chat_id=cid_opt, media_only=media_only, limit=81,
                    before_id=int(qs["before"][0]) if "before" in qs else None,
                    preview=qs.get("preview") == ["1"],
                )
                self._send_json({"query": q, "results": hits[:80], "has_more": len(hits) > 80})
                return
            if path == "/api/usb/devices":
                self._send_json(detect_usb_devices())
                return
            if path == "/api/usb/status":
                app = self.server.app
                session = qs.get("log_session", [""])[0]
                offset = int(qs.get("log_from", ["0"])[0])
                storage = app.backup_storage()
                self._send_json({**app.usb_manager.get_state(session, offset), "automation": app.usb_auto.status(),
                                 "storage": storage})
                return
            if path == "/api/usb/staged":
                manager = self.server.app.usb_manager
                if not manager.db.external.connected():
                    self._send_json({"staged": [], "offline": True})
                    return
                if qs.get("summary") == ["1"]:
                    summary = {}
                    self._send_json({"staged": manager.list_staged_backups(summary=summary), **summary})
                else:
                    self._send_json({"staged": manager.list_staged_backups()})
                return
            if path == "/api/sync/progress":
                self._send_json(self.server.app.sync_snapshot())
                return
            if path == "/api/sync/conflicts":
                self._send_json({"conflicts": self.server.app.db.conflict_samples()})
                return
            if path == "/api/merge/progress":
                self._send_json({"progress": self.server.app.merge.progress})
                return
            if path == "/api/sync/status":
                app = self.server.app
                self._send_json({
                    "coverage": app.db.beta_coverage(),
                    "compact": compact_archive.status(app.db),
                    "cloud_sync": get_cloud_sync_status(app.db),
                    "ai_archive": get_ai_archive_status(app.db, app.ai_archive_dir),
                    "sync_filter": app.db.get_sync_filter(),
                })
                return
            if path == "/api/sync/filter":
                app = self.server.app
                self._send_json({
                    "sync_filter": app.db.get_sync_filter(),
                    "chats": app.db.list_chats(limit=None),
                })
                return
            if path == "/api/enrich/status":
                self._send_json(self.server.app.enrich_manager.get_status())
                return
            if path == "/api/enrich/config":
                self._send_json({"config": self.server.app.enrich_manager.get_config()})
                return
            if path == "/api/settings":
                self._send_json({
                    "settings": self.server.app.db.get_all_settings(redact_secrets=True),
                    "data_dir": str(self.server.app.config.data_dir),
                })
                return
            if path == "/api/ai-skills":
                app = self.server.app
                ai_st = get_ai_archive_status(app.db, app.ai_archive_dir)
                self._send_json(list_ai_skills(ai_st["target_dir"], stats=ai_st))
                return
            if path == "/api/ai-skills/download":
                app = self.server.app
                target = (qs.get("target") or [""])[0].strip()
                ai_st = get_ai_archive_status(app.db, app.ai_archive_dir)
                data, ctype, fname = build_skill_download(target, ai_st["target_dir"])
                self._send_bytes(data, ctype, filename=fname)
                return
            if path.startswith("/api/export/"):
                fmt = path[len("/api/export/"):].strip().lower()
                cid_opt = self._optional_chat_id(qs)
                self._handle_export(fmt, cid_opt)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": f"Server error: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    # ── POST Routing ──────────────────────────────────────────────────────

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_host():
            self._send_json({"error": "Invalid Host header"}, status=HTTPStatus.FORBIDDEN)
            return
        if not self._check_origin():
            self._send_json({"error": "Invalid Origin/Referer"}, status=HTTPStatus.FORBIDDEN)
            return
        if not self._is_authenticated():
            # Windows can reset the connection before delivering the 401 if
            # small POST bodies are left unread. Discard bounded bytes only.
            self.close_connection = True
            previous = self.connection.gettimeout()
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if 0 < length <= 16384:
                    self.connection.settimeout(.25)
                    self.rfile.read(length)
            except (OSError, ValueError):
                pass
            finally:
                self.connection.settimeout(previous)
            self._send_json({"error": "Unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
            return

        path = urlparse(self.path).path
        app = self.server.app
        if path == "/api/updates/install":
            try:
                body = self._read_json_body()
                if body.get("confirm") is not True:
                    raise ValueError("Confirm the update before starting Setup.")
                app.begin_update(body.get("version"))
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
                return
            try:
                self._send_json(app.updates.status())
            finally:
                self.server.shutdown()
            return
        with app.request_lock:
            if app.updates.installing:
                self._send_json({"error": "Vault is restarting for an update."}, status=HTTPStatus.CONFLICT)
                return
            if app.moving_storage or (path == "/api/storage/external" and app.active_posts):
                self._send_json({"error": "Storage is busy. Wait for the current operation to finish."},
                                status=HTTPStatus.CONFLICT)
                return
            if path == "/api/storage/external":
                app.moving_storage = True
            app.active_posts += 1
        try:
            self._handle_post(path, app)
        finally:
            with app.request_lock:
                app.active_posts -= 1
                if path == "/api/storage/external":
                    app.moving_storage = False

    def _handle_post(self, path: str, app: VaultApp) -> None:
        try:
            if path == "/api/desktop/quit" and app.desktop_attached:
                if self._read_json_body() != {"confirm": True}:
                    raise ValueError("Confirm closing Vault.")
                app.usb_auto.stop.set()
                self._send_json({"closing": True})
                self.server.shutdown()
                return
            if path == "/api/updates":
                self._send_json(app.updates.request(self._read_json_body()))
                return

            if path == "/api/import/previous-vault":
                from .previous import import_previous, previous_root
                body = self._read_json_body()
                if body != {"confirm": True}:
                    raise ValueError("Confirm the local Vault import first.")
                with app.sync_lock, app.usb_manager.previous_import_session():
                    report = import_previous(app.db, previous_root())
                self._send_json(report)
                return

            if path == "/api/import/apple-backups":
                self._read_json_body()
                self._send_json({"backups": discover_apple_backups()})
                return

            if path == "/api/import/media-sources":
                body = self._read_json_body()
                if body.keys() != {"path"} or not isinstance(body["path"], str) or not body["path"]:
                    raise ValueError("Choose a completed Sync & Pick Chats backup.")
                device = app.usb_manager.selected_media_device(body["path"])
                sources = discover_original_sources(app.usb_manager.staging_root, device)
                self._send_json({"sources": sources})
                return

            if path == "/api/usb/automation":
                self._send_json(app.usb_auto.configure(self._read_json_body()))
                return

            if path == "/api/usb/start":
                body = self._read_json_body()
                pick = body.get("pick_chats", False)
                include_media = body.get("include_media", False)
                if not isinstance(include_media, bool):
                    raise ValueError("Invalid media backup mode.")
                if not isinstance(pick, bool):
                    raise ValueError("Invalid chat selection mode.")
                if body.get("password") is not None and not isinstance(body["password"], str):
                    raise ValueError("Invalid backup password.")
                remember = body.get("remember_password", False)
                if type(remember) is not bool or (remember and (pick or not body.get("password"))):
                    raise ValueError("Enter a password for a standard iPhone backup to remember it.")
                if body.get("use_saved") is True:
                    if pick or body.get("password") is not None or remember:
                        raise ValueError("Saved passwords are for standard USB backups only.")
                    self._send_json(app.usb_auto.start_saved(
                        body.get("udid"), include_media=include_media,
                        incremental=bool(body.get("incremental", True)),
                    ))
                    return
                state = app.usb_manager.start_backup(
                    udid=str(body.get("udid") or ""),
                    pick_chats=pick,
                    include_media=not pick and include_media,
                    incremental=bool(body.get("incremental", True)),
                    backup_password=body.get("password") or None,
                    remember_verified=app.usb_auto.remember_after_import(body.get("udid")) if remember else None,
                )
                self._send_json(state)
                return

            if path == "/api/usb/cancel":
                self._send_json(app.usb_manager.cancel())
                return

            if path == "/api/usb/import-staged":
                body = self._read_json_body()
                with app.sync_lock:
                    self._check_expected_filter(body)
                    raw_selected = body.get("selected_chat_jids")
                    if raw_selected is None:
                        raw_selected = body.get("include_jids")
                    include_jids = None
                    if raw_selected is not None:
                        if not isinstance(raw_selected, list):
                            raise ValueError("selected_chat_jids must be a list of chat JIDs.")
                        include_jids = [str(j) for j in raw_selected if str(j or "").strip()]
                    pw = body.get("backup_password")
                    if pw is None:
                        pw = body.get("password")
                    remember = body.get("remember_password", False)
                    session = body.get("ready_session")
                    if session is not None:
                        self._check_expected_filter(body, required=True, allow_empty=True)
                        if not isinstance(session, str) or not session or not body.get("path"):
                            raise ValueError("Choose the completed backup again.")
                    if type(remember) is not bool or (remember and (
                            not isinstance(pw, str) or not pw or not body.get("path") or include_jids is not None)):
                        raise ValueError("Choose a complete iPhone backup and enter its password.")
                    pw_str = str(pw) if pw else None
                    try:
                        report = app.usb_manager.import_staged_backup(
                            path=str(body.get("path") or "") or None,
                            udid=str(body.get("udid") or "") or None,
                            backup_password=pw_str,
                            include_jids=include_jids,
                            ready_session=session,
                            remember_verified=app.usb_auto.remember_after_import(body.get("udid")) if remember else None,
                        )
                    finally:
                        pw_str = None
                    if body.get("path") and app.usb_manager.is_pick_chats_path(body["path"]):
                        _remember_selection(app.db, Path(body["path"]), body, include_jids)
                    self._send_json({
                        "report": report.to_dict(),
                        "sync_filter": app.db.get_sync_filter(),
                        "hooks": app.usb_manager.last_import_hooks or {},
                    })
                    return

            if path == "/api/import/upload":
                self._handle_upload_import()
                return

            if path == "/api/import/preview-ios":
                body = self._read_json_body()
                raw_path = str(body.get("path") or "").strip()
                if not raw_path:
                    raise ValueError("Please provide a local iTunes backup folder or ChatStorage.sqlite path.")
                source = Path(raw_path).expanduser().resolve()
                if app.usb_manager.is_pick_chats_path(source):
                    app.usb_manager.check_picker_preview(source)
                pw = body.get("backup_password")
                if pw is None:
                    pw = body.get("password")
                pw_str = str(pw) if pw else None
                try:
                    preview = preview_ios_chats(source, backup_password=pw_str)
                finally:
                    pw_str = None
                if (source / "Manifest.db").is_file() or app.usb_manager.is_pick_chats_path(source):
                    saved = app.db.get_setting(_selection_key(source))
                    if saved:
                        try:
                            previous = json.loads(saved)
                        except ValueError:
                            previous = []
                        if isinstance(previous, list):
                            available = {row["jid"] for row in preview["chats"]}
                            preview["previous_selection"] = [
                                jid for jid in previous if isinstance(jid, str) and jid in available
                            ]
                self._send_json(preview)
                return

            if path in ("/api/import/media-plan", "/api/import/selected-media"):
                body = self._read_json_body()
                confirm = path == "/api/import/selected-media"
                with app.sync_lock:
                    if confirm:
                        self._check_expected_filter(body, required=True, allow_empty=True)
                    result = app.select_media(body, confirm=confirm)
                self._send_json(result)
                return

            if path == "/api/import/legacy-csv":
                body = self._read_json_body()
                dry_run = body.get("dry_run", True)
                if type(dry_run) is not bool:
                    raise ValueError("Choose preview or import.")
                with app.sync_lock, app.usb_manager.previous_import_session():
                    plan = None
                    if not dry_run:
                        plan = body.get("plan")
                        if body.get("confirm") is not True or not isinstance(plan, str) or not plan:
                            raise ValueError("Preview the CSV and confirm the import first.")
                        self._check_expected_filter(body, required=True, allow_empty=True)
                    report = legacy_csv.review(app.db, body.get("path"), confirmed_plan=plan)
                    hooks = app._post_import_hooks() if not dry_run and report["new"] else {}
                    self._send_json(dict(report, dry_run=dry_run, sync_filter=app.db.get_sync_filter(),
                                         sync_folder=app.db.get_setting("sync_folder"), hooks=hooks))
                return

            if path == "/api/reader/preferences":
                body = self._read_json_body()
                with app.sync_lock:
                    app.usb_manager._check_idle()
                    result = reader.save_preferences(app.db, body.get("pc_name"), body.get("time_zone"))
                self._send_json(result)
                return

            if path == "/api/usb/backup-reminder":
                self._read_json_body()
                with app.sync_lock:
                    state = app.usb_manager.get_state()
                    due = state["status"] not in ("running", "importing") and reader.reminder_due(app.db)
                    if due:
                        app.db.set_setting("last_backup_reminder", str(time.time()))
                self._send_json({"due": due, "last_import": reader.phone_import(app.db),
                                 "waiting": state["phase"] == "awaiting_password"})
                return

            if path == "/api/import/local-path":
                body = self._read_json_body()
                with app.sync_lock:
                    self._check_expected_filter(body)
                    kind = str(body.get("kind") or "auto").strip().lower()
                    raw_path = str(body.get("path") or "").strip()
                    media_dir_raw = str(body.get("media_dir") or "").strip()
                    pw = body.get("backup_password")
                    if pw is None:
                        pw = body.get("password")
                    pw_str = str(pw) if pw else None
                    raw_selected = body.get("selected_chat_jids")
                    if raw_selected is None:
                        raw_selected = body.get("include_jids")
                    include_jids = None
                    if raw_selected is not None:
                        if not isinstance(raw_selected, list):
                            raise ValueError("selected_chat_jids must be a list of chat JIDs.")
                        include_jids = [str(j) for j in raw_selected if str(j or "").strip()]

                    if not raw_path:
                        raise ValueError("Please provide a local file or folder path.")
                    target = Path(raw_path).expanduser().resolve()
                    if not target.exists():
                        raise FileNotFoundError(f"Path not found: {target}")

                    if include_jids is not None and target.is_file() and target.suffix.lower() in (".txt", ".zip"):
                        raise ValueError("Selected chats require the iOS source you previewed.")
                    if app.usb_manager.is_pick_chats_path(target):
                        raise ValueError("Use the staged backup picker to select chats from this USB backup.")
                    text_only = body.get("whatsapp_text_only", False)
                    if not isinstance(text_only, bool):
                        raise ValueError("Invalid WhatsApp text-only setting.")
                    if text_only:
                        if not (target.is_dir() and (target / "Manifest.db").is_file()):
                            raise ValueError("Text-only backup import requires an Apple backup folder.")
                        if not include_jids:
                            raise ValueError("Select at least one chat before importing.")
                    if kind == "itunes_backup" or (target.is_dir() and (target / "Manifest.db").is_file()):
                        try:
                            report = app.import_apple_folder(
                                target,
                                include_jids=include_jids,
                                backup_password=pw_str,
                                whatsapp_text_only=text_only,
                            )
                        finally:
                            pw_str = None
                    elif target.is_file() and target.suffix.lower() == ".zip":
                        report = import_whatsapp_zip(app.db, target)
                    elif target.is_file() and target.suffix.lower() == ".txt":
                        report = import_whatsapp_txt(app.db, target)
                    elif target.is_file() and target.suffix.lower() in (".sqlite", ".db", ".sqlite3"):
                        mroot = Path(media_dir_raw).expanduser().resolve() if media_dir_raw else target.parent
                        report = import_chatstorage_sqlite(
                            app.db, target, media_root=mroot, include_jids=include_jids
                        )
                    elif target.is_dir() and (target / "ChatStorage.sqlite").is_file():
                        mroot = Path(media_dir_raw).expanduser().resolve() if media_dir_raw else target
                        report = import_chatstorage_sqlite(
                            app.db, target / "ChatStorage.sqlite", media_root=mroot, include_jids=include_jids
                        )
                    else:
                        raise ValueError(
                            "Unsupported path. Choose an iTunes/Apple Devices backup folder (with Manifest.db), "
                            "a ChatStorage.sqlite file, or an exported WhatsApp .zip/.txt file."
                        )

                    try:
                        if text_only:
                            _remember_selection(app.db, target, body, include_jids)
                        hooks = app._post_import_hooks(report)
                    finally:
                        app.saved_import = None
                    self._send_json({"report": report.to_dict(), "hooks": hooks, "sync_filter": app.db.get_sync_filter()})
                    return

            if path == "/api/storage/external" and app.desktop_attached:
                self._send_json(app.change_storage(self._read_json_body()))
                return

            if path == "/api/merge" and app.desktop_attached:
                body = self._read_json_body()
                if not app.sync_lock.acquire(blocking=False):
                    raise RuntimeError("Wait for the current sync or merge to finish.")
                try:
                    worker = app.enrich_manager.worker
                    if worker and worker.is_alive():
                        raise RuntimeError("Wait for media processing to finish.")
                    with app.usb_manager.previous_import_session():
                        result = app.merge.run(app.db, body)
                finally:
                    app.sync_lock.release()
                self._send_json(result)
                return

            if path == "/api/storage/upload":
                from .onedrive import connect
                body = self._read_json_body()
                action = body.get("action")
                if action == "pause":
                    app.db.set_setting("upload_paused", "1")
                elif action in ("direct", "folder", "resume"):
                    if not app.sync_lock.acquire(blocking=False):
                        raise RuntimeError("Wait for the current sync to stop, then try again.")
                    try:
                        app.usb_manager._check_idle()
                        self._check_expected_filter(body, required=True, allow_empty=True)
                        if not body.get("folder") or app.db.get_setting("sync_folder") != body["folder"]:
                            raise ValueError("Location changed. Reload Storage.")
                        if action == "direct":
                            app.db.set_setting("upload_paused", "0")
                            try:
                                connect(app.db)
                            except Exception:
                                app.db.set_setting("upload_paused", "1")
                                raise
                        elif action == "folder":
                            app.db.set_settings({"direct_id": "", "folder_copy_confirmed": "1", "upload_paused": "0"})
                        elif app.db.get_setting("direct_id"):
                            app.db.set_setting("upload_paused", "0")
                        else:
                            raise ValueError("Choose direct upload or folder copies.")
                    finally:
                        app.sync_lock.release()
                else:
                    raise ValueError("Unknown upload action.")
                self._send_json({"ok": True})
                return

            if path == "/api/storage/space":
                from .storage_space import review, check_cleanup, destination
                body = self._read_json_body()
                if not app.space_scan.acquire(blocking=False):
                    raise ValueError("A disk review is already running.")
                try:
                    if body.get("verified"):
                        folder = destination(app)
                        if str(folder) != body["verified"]:
                            raise ValueError("Folder changed. Check disk space again.")
                        check_cleanup(app, folder)
                        os.startfile(str(folder))
                        result = {"opened": True}
                    else:
                        result = review(app)
                finally:
                    app.space_scan.release()
                self._send_json(result)
                return

            if path == "/api/sync/auto":
                self._read_json_body()
                self._send_json(app.auto_sync())
                return

            if path in ("/api/sync/config", "/api/sync/now", "/api/sync/filter",
                        "/api/sync/compact", "/api/ai-archive/rebuild"):
                # Read request data before acquiring the lock. Scope changes must
                # not race a publish started by USB, enrichment or manual sync.
                body = self._read_json_body()
                with app.sync_lock:
                    self._handle_sync_action(path, body)
                return

            if path == "/api/ai-archive/estimate":
                body = self._read_json_body()
                with app.sync_lock:
                    self._check_expected_filter(body, required=True)
                    estimate = app.db.archive_media_size(body["expected_filter"]["effective_chat_ids"])
                    estimate["free_bytes"] = shutil.disk_usage(app.db.db_path.parent).free
                self._send_json(estimate)
                return

            if path == "/api/ai-archive/folder":
                try:
                    body = self._read_json_body()
                except ValueError:
                    with app.sync_lock:
                        app.latest_ai_snapshot = None
                    raise
                with app.sync_lock:
                    # A failed request must never lead the UI to open a previous export.
                    app.latest_ai_snapshot = None
                    self._check_expected_filter(body, required=True)
                    include_media = body.get("include_media", False)
                    if body.keys() - {"expected_filter", "include_media"} or not isinstance(include_media, bool):
                        raise ValueError("Provide only the saved privacy selection and a boolean include_media.")
                    report = create_ai_folder(
                        app.db,
                        include_media=include_media,
                        expected_chat_ids=body["expected_filter"]["effective_chat_ids"],
                    )
                    app.latest_ai_snapshot = app.snapshot_identity(Path(report["target_dir"]))
                self._send_json(report)
                return

            if path == "/api/system/open-folder":
                body = self._read_json_body()
                key = body.get("target")
                if not isinstance(key, str) or "path" in body:
                    raise ValueError("Arbitrary paths are not allowed. Pass an allowed vault folder 'target' key.")
                if key.strip().lower() == "ai_snapshot":
                    if body.keys() - {"target", "expected_path"}:
                        raise ValueError("Unexpected AI folder options.")
                    with app.sync_lock:
                        res = app.open_allowed_folder(key, expected_path=body.get("expected_path"))
                else:
                    res = app.open_allowed_folder(key)
                self._send_json(res)
                return

            if path == "/api/backup/verify":
                raw_path = self._read_json_body().get("path")
                if not isinstance(raw_path, str):
                    raise ValueError("Enter a portable ZIP path.")
                archive = Path(raw_path.strip().strip('"')).expanduser()
                if archive.suffix.lower() != ".zip" or not archive.is_file():
                    raise ValueError("Choose an existing WhatsApp Vault portable ZIP file.")
                report = verify_bundle(archive)
                self._send_json({key: report[key] for key in (
                    "scope", "chats_count", "messages_count", "media_files_count"
                )})
                return

            if path == "/api/search/rebuild":
                app.db.rebuild_search_indexes()
                self._send_json({"ok": True})
                return

            if path == "/api/integrity":
                self._send_json(app.db.check_integrity())
                return

            if path == "/api/enrich/config":
                body = self._read_json_body()
                cfg = app.enrich_manager.update_config(body)
                self._send_json({"config": cfg, "status": app.enrich_manager.get_status()})
                return

            if path == "/api/enrich/start":
                body = self._read_json_body()
                kinds = body.get("kinds")
                if kinds is not None and not isinstance(kinds, list):
                    raise ValueError("kinds must be a list of media kinds.")
                if "config" in body and not isinstance(body["config"], dict):
                    raise ValueError("Invalid media settings.")
                with app.sync_lock:
                    self._check_expected_filter(body)
                    st = app.enrich_manager.start(
                        force=body.get("force", False),
                        kinds=kinds,
                        config_updates=body.get("config"),
                    )
                self._send_json(st)
                return

            if path == "/api/enrich/cancel":
                self._send_json(app.enrich_manager.cancel())
                return

            if path == "/api/settings":
                body = self._read_json_body()
                for k in ("theme", "ai_archive_enabled"):
                    if k in body:
                        val = body[k]
                        if isinstance(val, bool):
                            val = "1" if val else "0"
                        app.db.set_setting(k, str(val))
                self._send_json({"settings": app.db.get_all_settings(redact_secrets=True)})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except RuntimeError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": f"Server error: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    # ── Specific Handlers ─────────────────────────────────────────────────

    def _check_expected_filter(
        self, body: dict[str, Any], *, required: bool = False, allow_empty: bool = False,
    ) -> None:
        """Reject stale browser actions under the same lock used to publish."""
        if not required and "expected_filter" not in body:
            return  # Existing API clients use the latest saved selection.
        expected = body.get("expected_filter")
        current = self.server.app.db.get_sync_filter()
        keys = {"mode", "allowed_chat_ids", "name_patterns", "effective_chat_ids"}
        if required:
            if not isinstance(expected, dict) or not keys <= expected.keys() <= current.keys():
                raise ValueError("Provide the saved privacy selection before continuing.")
            # JSON booleans and floating point values must never compare equal to chat IDs.
            for key, value in expected.items():
                if type(value) is not type(current[key]):
                    raise ValueError("Invalid saved privacy selection.")
                if isinstance(value, list):
                    item_type = str if key == "name_patterns" else int
                    if any(type(item) is not item_type for item in value):
                        raise ValueError("Invalid saved privacy selection.")
            keys = set(expected)
        if not isinstance(expected, dict) or any(expected.get(k) != current[k] for k in keys):
            raise RuntimeError("Privacy settings changed. Reload and review the saved selection before trying again.")
        if required and (current["needs_review"] or (not allow_empty and not current["effective_chat_ids"])):
            raise ValueError("Review and save a privacy selection with at least one chat first.")

    def _handle_sync_action(self, path: str, body: dict[str, Any]) -> None:
        app = self.server.app
        if path == "/api/sync/compact":
            current = app.db.get_setting(compact_archive.FOLDER_KEY)
            if body.get("previous_folder") != current:
                raise RuntimeError("Compact archive folder changed. Reload settings first.")
            action = body.get("action")
            if action == "disconnect":
                app.db.set_settings({compact_archive.FOLDER_KEY: "", "compact_pending": "0", "compact_last": "{}"})
            elif action in ("save", "refresh"):
                self._check_expected_filter(body, required=True, allow_empty=bool(current))
                folder = body.get("folder") if action == "save" else None
                if action == "save" and (not isinstance(folder, str) or not folder.strip()):
                    raise ValueError("Enter the full path of a new or empty folder.")
                if current and action == "save" and current != folder:
                    raise ValueError("Disconnect the previous archive before choosing another folder.")
                compact_archive.publish(app.db, folder)
            else:
                raise ValueError("Invalid compact archive action.")
            self._send_json({"compact": compact_archive.status(app.db)})
            return
        self._check_expected_filter(body)
        if path == "/api/sync/config":
            if "sync_folder" in body:
                new_folder = str(body.get("sync_folder") or "").strip()
                if body.get("storage_v2") is True or app.db.get_setting("sync_v2_id"):
                    from .cloud_sync import connect_beta, inspect_destination
                    if body.get("inspect") is True or "destination" in body:
                        self._check_expected_filter(body, required=True, allow_empty=True)
                        if body.get("inspect") is True:
                            self._send_json(inspect_destination(app.db, new_folder))
                            return
                        if not new_folder or not isinstance(body["destination"], dict):
                            raise ValueError("Review the destination before saving.")
                    connect_beta(app.db, new_folder, reviewed=body.get("destination"))
                    app.folder_progress = {"state": "idle", "run": ""}
                    self._send_json({"cloud_sync": get_cloud_sync_status(app.db),
                                     "ai_archive": get_ai_archive_status(app.db, app.ai_archive_dir)})
                    return
                prev_folder = app.db.get_setting("sync_folder", "").strip()
                if new_folder:
                    p = validate_sync_folder(app.db, Path(new_folder))
                    if not p.is_dir() and app.db.pending_archive_cleanup(p):
                        raise RuntimeError("Reconnect the shared folder to finish privacy cleanup.")
                    p.mkdir(parents=True, exist_ok=True)
                    new_folder = str(p)
                app.db.set_setting("sync_folder", new_folder)
                if new_folder and new_folder != prev_folder:
                    app.db.reset_push_watermarks()
            if "ai_archive_enabled" in body:
                app.db.set_setting(
                    "ai_archive_enabled", "1" if body["ai_archive_enabled"] else "0"
                )
            if "machine_id" in body and str(body["machine_id"]).strip():
                clean_mid = "".join(
                    c for c in str(body["machine_id"]).strip() if c.isalnum() or c in "-_"
                )[:40]
                if clean_mid:
                    app.db.set_setting("machine_id", clean_mid)
            self._send_json({
                "cloud_sync": get_cloud_sync_status(app.db),
                "ai_archive": get_ai_archive_status(app.db, app.ai_archive_dir),
            })
            return

        if path == "/api/sync/now":
            sync_folder = app.db.get_setting("sync_folder", "").strip()
            if not sync_folder:
                raise ValueError("Configure a shared sync folder (Google Drive / OneDrive / NAS) first.")
            ai_on = app.db.get_setting("ai_archive_enabled", "1") != "0"
            report = app.sync_folder(Path(sync_folder), refresh_ai_archive=ai_on)
            warning = ""
            if ai_on:
                try:
                    build_ai_archive(app.db, app.ai_archive_dir, full_rebuild=False, automatic=True)
                except Exception:
                    warning = "Messages synced locally. AI index refresh failed. Close open archive files and retry before sharing."
            self._send_json({
                "ai_archive_warning": warning,
                **compact_archive.refresh(app.db),
                "report": report.to_dict(),
                "cloud_sync": get_cloud_sync_status(app.db),
                "ai_archive": get_ai_archive_status(app.db, app.ai_archive_dir),
            })
            return

        if path == "/api/sync/filter":
            if "chat_id" in body or "sync_enabled" in body:
                if (type(body.get("chat_id")) is not int or not 0 < body["chat_id"] <= 2**63 - 1
                        or not isinstance(body.get("sync_enabled"), bool)):
                    raise ValueError("Expected a positive chat ID and a boolean sync_enabled.")
                sf = app.db.set_chat_sync_enabled(body["chat_id"], body["sync_enabled"])
            else:
                mode = body.get("mode") if "mode" in body else None
                allowed_ids = body.get("allowed_chat_ids") if "allowed_chat_ids" in body else None
                patterns = body.get("name_patterns") if "name_patterns" in body else None
                if "allowed_chat_ids" in body and not isinstance(allowed_ids, list):
                    raise ValueError("allowed_chat_ids must be a list of chat IDs.")
                if patterns is not None:
                    if isinstance(patterns, str):
                        patterns = [p.strip() for p in patterns.split(",") if p.strip()]
                    elif not isinstance(patterns, list):
                        raise ValueError("name_patterns must be a list of strings.")
                sf = app.db.set_sync_filter(
                    mode=mode,
                    allowed_chat_ids=allowed_ids,
                    name_patterns=patterns,
                )

            # The scope change is durable. A drive or file error must not
            # make the browser believe the old scope is still in effect.
            sync_ai_report = None
            sync_folder = app.db.get_setting("sync_folder", "").strip()
            ai_on = app.db.get_setting("ai_archive_enabled", "1") != "0"
            if sync_folder:
                report = refresh_shared_archive(app.db, Path(sync_folder), enabled=ai_on)
                if report:
                    sync_ai_report = report.to_dict()
            status = get_cloud_sync_status(app.db)
            compact = compact_archive.refresh(app.db)
            warning = ""
            if (app.ai_archive_dir / "INDEX.md").exists():
                try:
                    build_ai_archive(app.db, app.ai_archive_dir, full_rebuild=False, automatic=True)
                except Exception:
                    warning = "Privacy settings saved. The local AI index may still contain earlier chats. Refresh before sharing."
            if status["ai_cleanup_pending"]:
                warning = (
                    "Privacy selection saved. Previously included chats may still be readable in the shared "
                    "archive. Reconnect the drive, close any open archive files and use Sync Now to retry cleanup."
                )

            if compact.get("compact_error"):
                warning = (warning + " " + compact["compact_error"]).strip()
            self._send_json({
                "sync_filter": sf,
                "chats": app.db.list_chats(limit=None),
                "cloud_sync": status,
                "ai_archive": get_ai_archive_status(app.db, app.ai_archive_dir),
                "sync_ai_report": sync_ai_report,
                "sync_ai_warning": warning,
            })
            return

        if path == "/api/ai-archive/rebuild":
            full = bool(body.get("full_rebuild", True))
            local_rep = build_ai_archive(app.db, app.ai_archive_dir, full_rebuild=full)
            sync_rep = None
            sync_folder = app.db.get_setting("sync_folder", "").strip()
            if sync_folder and not app.db.get_setting("sync_v2_id"):
                report = refresh_shared_archive(app.db, Path(sync_folder), enabled=True, full_rebuild=full)
                if not report:
                    raise RuntimeError("Local archive rebuilt. Shared privacy cleanup pending. Retry Sync Now.")
                sync_rep = report.to_dict()
            self._send_json({
                "local_report": local_rep.to_dict(),
                "sync_folder_report": sync_rep,
                "ai_archive": get_ai_archive_status(app.db, app.ai_archive_dir),
            })
            return

    def _serve_static(self, rel_path: str) -> None:
        if ".." in rel_path or rel_path.startswith("/") or "\\" in rel_path:
            self._send_json({"error": "Invalid asset path"}, status=HTTPStatus.BAD_REQUEST)
            return
        full = (WEB_DIR / rel_path).resolve()
        if not full.is_relative_to(WEB_DIR.resolve()) or not full.is_file():
            self._send_json({"error": "Asset not found"}, status=HTTPStatus.NOT_FOUND)
            return
        mime = STATIC_MIME.get(full.suffix.lower(), "application/octet-stream")
        self._send_bytes(full.read_bytes(), mime)

    def _serve_media(self, sha256: str, *, voice: bool = False) -> None:
        if "/" in sha256 or "\\" in sha256 or ".." in sha256:
            self._send_json({"error": "Invalid media id"}, status=HTTPStatus.BAD_REQUEST)
            return
        rec = self.server.app.db.get_media(sha256)
        if not rec:
            self._send_json({"error": "Media not found"}, status=HTTPStatus.NOT_FOUND)
            return
        blob = self.server.app.media_store.resolve_rel_path(rec["rel_path"])
        if not blob:
            self._send_json({"error": "Media blob missing"}, status=HTTPStatus.NOT_FOUND)
            return
        if voice:
            from .voice_preview import voice_wav
            try:
                preview = voice_wav(blob)
            except Exception:
                self._send_json({"error": "Cannot preview this note. You can still save the original."},
                                status=HTTPStatus.UNPROCESSABLE_ENTITY)
                return
            self._send_bytes(preview, "audio/wav")
            return
        mime = (rec["mime_type"] or "").split(";", 1)[0].strip().lower()
        # Only passive formats may be rendered under the vault's own origin.
        if not re.fullmatch(r"(?:audio|video)/[a-z0-9.+-]+|image/(?:jpeg|png|gif|webp|avif|heic|bmp)", mime):
            mime = "application/octet-stream"
        self._stream_file(blob, mime, ranges=True)

    def _stream_file(self, path: Path, mime: str, *, ranges: bool = False) -> None:
        """Support seeking through audio/video without loading the entire blob."""
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            start, end = 0, size - 1
            requested = self.headers.get("Range") if ranges else None
            if requested:
                match = re.fullmatch(r"bytes=([0-9]{0,19})-([0-9]{0,19})", requested.strip())
                if match and match[1]:
                    start = int(match[1])
                    if match[2]:
                        end = min(end, int(match[2]))
                elif match and match[2]:
                    start = max(0, size - int(match[2]))
                else:
                    start = size
                if start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self._send_security_headers()
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(HTTPStatus.PARTIAL_CONTENT if requested else HTTPStatus.OK)
            self._send_security_headers()
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-store")
            if ranges:
                self.send_header("Accept-Ranges", "bytes")
                if requested:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if mime == "application/octet-stream":
                    self.send_header("Content-Disposition", "attachment")
            else:
                self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
            remaining = end - start + 1
            self.send_header("Content-Length", str(remaining))
            self.end_headers()
            stream.seek(start)
            try:
                while remaining:
                    chunk = stream.read(min(remaining, 256 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # Browsers routinely cancel one range when seeking to another.
                return

    def _handle_overview(self) -> None:
        app = self.server.app
        self._send_json({
            "version": __version__,
            "data_dir": str(app.config.data_dir),
            "stats": app.db.get_stats(),
            "recent_runs": app.db.list_sync_runs(limit=12),
            "usb": app.usb_manager.get_state(),
            "staged_backups": app.usb_manager.list_staged_backups(),
            "compact": compact_archive.status(app.db),
            "cloud_sync": get_cloud_sync_status(app.db),
            "ai_archive": get_ai_archive_status(app.db, app.ai_archive_dir),
            "sync_filter": app.db.get_sync_filter(),
            "enrich": app.enrich_manager.get_status(),
            "settings": app.db.get_all_settings(redact_secrets=True),
        })

    def _handle_upload_import(self) -> None:
        app = self.server.app
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            raise ValueError("Empty upload body.")
        if length > 250 * 1024 * 1024:
            raise ValueError("Upload exceeds 250 MB limit. Use Local Path Import for larger files.")
        raw_name = unquote(self.headers.get("X-Filename") or "upload.zip")
        safe_name = Path(raw_name).name or "upload.zip"
        ext = Path(safe_name).suffix.lower()
        if ext not in (".zip", ".txt", ".sqlite", ".db", ".sqlite3"):
            raise ValueError("Upload a WhatsApp export or an iOS ChatStorage database.")
        with tempfile.TemporaryDirectory(prefix="wavault-up-") as tmp:
            tmp_file = Path(tmp) / safe_name
            with tmp_file.open("xb") as output:
                while length:
                    chunk = self.rfile.read(min(length, 256 * 1024))
                    if not chunk:
                        raise ValueError("Upload was interrupted. Please retry.")
                    output.write(chunk)
                    length -= len(chunk)
            if ext == ".zip":
                report = import_whatsapp_zip(app.db, tmp_file)
            elif ext == ".txt":
                report = import_whatsapp_txt(app.db, tmp_file)
            elif ext in (".sqlite", ".db", ".sqlite3"):
                report = import_chatstorage_sqlite(app.db, tmp_file)
            else:
                raise ValueError(
                    "Unsupported file type. Upload a WhatsApp .zip export, .txt transcript, or iOS ChatStorage.sqlite."
                )

        hooks = app._post_import_hooks(report)
        self._send_json({"report": report.to_dict(), "hooks": hooks})

    def _handle_export(self, fmt: str, chat_id: Optional[int]) -> None:
        app = self.server.app
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        prefix = f"whatsapp-chat-{chat_id}-{stamp}" if chat_id is not None else f"whatsapp-vault-{stamp}"

        if fmt == "html":
            data = export_html(app.db, chat_id=chat_id, embed_media=True)
            self._send_bytes(data, "text/html; charset=utf-8", filename=f"{prefix}.html")
            return
        if fmt == "json":
            data = export_json(app.db, chat_id=chat_id)
            self._send_bytes(data, "application/json; charset=utf-8", filename=f"{prefix}.json")
            return
        if fmt == "csv":
            data = export_csv(app.db, chat_id=chat_id)
            self._send_bytes(data, "text/csv; charset=utf-8", filename=f"{prefix}.csv")
            return
        if fmt == "zip":
            with tempfile.TemporaryDirectory(prefix="wavault-exp-") as tmp:
                zpath = Path(tmp) / f"{prefix}.zip"
                export_zip_bundle(app.db, zpath, chat_id=chat_id, include_ai_archive=(chat_id is None))
                self._stream_file(zpath, "application/zip")
            return
        raise ValueError(f"Unknown export format: {fmt}")
