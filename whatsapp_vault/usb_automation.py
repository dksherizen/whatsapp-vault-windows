"""Opt-in, per-vault Windows credentials and local USB attachment detection."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import sys
import threading
from pathlib import Path

from .usb_sync import USBSyncManager, _DEVICE_ID


class WindowsPassword:
    """One phone per vault. Keep both the device binding and options with the secret."""

    def __init__(self, root: Path):
        identity = os.path.normcase(str(root.resolve())).encode("utf-8")
        self.target = "WhatsAppVault/USB/" + hashlib.sha256(identity).hexdigest()

    def read(self):
        import pywintypes
        import win32cred

        try:
            item = win32cred.CredRead(self.target, win32cred.CRED_TYPE_GENERIC, 0)
        except pywintypes.error as exc:
            if exc.winerror == 1168:  # ERROR_NOT_FOUND
                return None
            raise
        # pywin32 accepts Unicode on write and returns UTF-16LE bytes on read.
        record = json.loads(item["CredentialBlob"].decode("utf-16-le"))
        if (not _DEVICE_ID.fullmatch(record["udid"]) or type(record["enabled"]) is not bool
                or type(record["include_media"]) is not bool or not isinstance(record["password"], str)
                or not record["password"]):
            raise ValueError("Invalid USB credential.")
        return record

    def write(self, record):
        import win32cred

        win32cred.CredWrite({
            "Type": win32cred.CRED_TYPE_GENERIC, "TargetName": self.target,
            "UserName": "iPhone …" + record["udid"][-6:],
            "CredentialBlob": json.dumps(record, ensure_ascii=False),
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        }, 0)

    def forget(self):
        import pywintypes
        import win32cred

        try:
            win32cred.CredDelete(self.target, win32cred.CRED_TYPE_GENERIC, 0)
        except pywintypes.error as exc:
            if exc.winerror != 1168:
                raise


def attached_phones() -> set[str]:
    """Query the local mux without opening a session, pairing or prompting for trust."""
    if any(os.environ.get(k) for k in ("USBMUXD_SOCKET_ADDRESS", "PYMOBILEDEVICE3_USBMUX")):
        raise RuntimeError("A local USB connection is required.")
    from pymobiledevice3.usbmux import list_devices

    async def devices():
        result = list_devices()
        return await asyncio.wait_for(result, 5) if inspect.isawaitable(result) else result

    return {d.serial.casefold() for d in asyncio.run(devices()) if d.connection_type == "USB"}


class UsbAutomation:
    def __init__(self, manager: USBSyncManager, store=None):
        self.manager = manager
        self.store = store or WindowsPassword(getattr(manager, "credential_root", None) or manager.staging_root.parent)
        self.available = store is not None or sys.platform == "win32"
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.device = self.notice = ""
        self._revision = 0
        self.enabled = self.connected = self.include_media = False
        self.absent = 0
        if self.available:
            try:
                self._apply(self.store.read())
            except ImportError:
                self.available = False
            except Exception:
                self.notice = "Could not read Windows Credential Manager. Save the password again or forget it."

    def _apply(self, record):
        self._revision += 1
        was_enabled = self.enabled
        self.device = record["udid"] if record else ""
        self.enabled = bool(record and record["enabled"])
        self.include_media = bool(record and record["include_media"])
        self.connected = self.connected and was_enabled and self.enabled
        self.absent = 0
        self.notice = ""
        if self.enabled and self.thread is None:
            self.thread = threading.Thread(target=self._watch, daemon=True, name="vault-usb-watch")
            self.thread.start()

    def status(self):
        with self.lock:
            return dict(available=self.available, udid=self.device, enabled=self.enabled,
                        include_media=self.include_media, notice=self.notice)

    def _read(self, device):
        try:
            record = self.store.read()
        except Exception:
            record = None
        if (not record or not isinstance(device, str) or not device
                or record["udid"].casefold() != device.casefold() or self.device.casefold() != device.casefold()):
            raise ValueError("Select the saved iPhone or save its password again.")
        return record

    def remember_after_import(self, device):
        """Issue a one-job save callback. Never enable the USB watcher as a side effect."""
        if not self.available:
            raise ValueError("Windows Credential Manager is unavailable. Uncheck Remember to continue.")
        if not isinstance(device, str) or not _DEVICE_ID.fullmatch(device):
            raise ValueError("Choose an iPhone before remembering its password.")
        with self.lock:
            if self.device and self.device.casefold() != device.casefold():
                raise ValueError("Another iPhone has a saved password. Uncheck Remember or forget it first.")
            revision = self._revision

        def save(verified_device, password):
            with self.lock:
                # Forget, pause or replacement during a long job must win.
                if revision != self._revision or device.casefold() != verified_device.casefold():
                    return False
                record = dict(udid=device, password=password, enabled=self.enabled, include_media=self.include_media)
                self.store.write(record)
                self._apply(record)
                return True

        return save

    def configure(self, body):
        action = body.get("action")
        device = body.get("udid")
        if not self.available:
            raise ValueError("Windows Credential Manager is unavailable.")
        if action == "save":
            password = body.get("password")
            if not isinstance(password, str) or not password:
                raise ValueError("Enter the USB backup password first.")
            if not isinstance(device, str) or not _DEVICE_ID.fullmatch(device):
                raise ValueError("Choose an iPhone first.")
            known = any(item["udid"] == device and item["encrypted"]
                        for item in self.manager.list_staged_backups())
            if not known:
                try:
                    known = device.casefold() in attached_phones()
                except Exception:
                    pass
            if not known:
                raise ValueError("Detect the connected iPhone or choose its encrypted backup first.")
        with self.lock:
            if action == "forget":
                try:
                    self.store.forget()
                except Exception:
                    raise RuntimeError("Windows could not remove the saved password.") from None
                self._apply(None)
                return self.status()
            if action not in ("save", "update") or any(
                type(body.get(key)) is not bool for key in ("enabled", "include_media")
            ):
                raise ValueError("Invalid automatic backup options.")
            if action == "update":
                password = self._read(device)["password"]
            elif self.device and self.device != device:
                raise ValueError("Forget the saved iPhone before saving a different one.")
            record = dict(udid=device, password=password, enabled=body["enabled"], include_media=body["include_media"])
            try:
                self.store.write(record)
            except Exception:
                raise RuntimeError("Windows could not save this password. Check Credential Manager.") from None
            self._apply(record)
            return self.status()

    def start_saved(self, device, *, include_media, incremental, automatic=False):
        with self.lock:
            record = self._read(device)
            if automatic:
                if not self.enabled or not record["enabled"] or record["include_media"] != self.include_media:
                    raise ValueError("Automatic backup settings changed.")
                include_media, incremental = record["include_media"], True
            job = self.manager.start_backup(udid=device, include_media=include_media, incremental=incremental,
                                            backup_password=record["password"], saved_usb=True, automatic=automatic)
            self.connected = True
            self.absent = 0
            return job

    def _watch(self):
        while not self.stop.is_set():
            if self.enabled:
                try:
                    self.poll(attached_phones())
                except Exception:
                    # A failed query is not a disconnect. Never log provider exceptions.
                    with self.lock:
                        if self.enabled:
                            self.notice = "USB detection unavailable. Check Apple Devices and the USB cable."
            self.stop.wait(2)

    def poll(self, devices):
        with self.lock:
            if not self.enabled or self.stop.is_set():
                return
            if self.device.casefold() not in devices:
                self.absent += 1
                if self.absent >= 2:
                    self.connected = False
                    self.notice = ""
                return
            self.absent = 0
            if self.connected:
                self.notice = ""
                return
            current = self.manager.get_state()
            if current["phase"] == "awaiting_password" and current["ready_path"]:
                self.notice = "Enter the backup password to finish the saved import."
                return
            if current["status"] == "error" and current["backup_saved"] and current["ready_path"]:
                self.notice = "Retry the saved import before starting another backup."
                return
            if current["status"] in ("running", "importing"):
                if current["udid"].casefold() == self.device.casefold():
                    self.connected = True
                return
            try:
                self.start_saved(self.device, include_media=self.include_media, incremental=True, automatic=True)
                self.notice = ""
            except ValueError:
                self.enabled = False
                self.notice = "Automatic backup paused. Save the password again or forget it."
            except RuntimeError:
                self.notice = "Waiting for Vault and Apple USB support to be ready."
