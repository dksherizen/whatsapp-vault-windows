"""Tests for pymobiledevice3 filtered WhatsApp-only USB command builder & progress parser."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from whatsapp_vault.usb_sync import (
    WHATSAPP_REGEX_DB_ONLY,
    WHATSAPP_REGEX_WITH_MEDIA,
    build_filtered_backup_command,
    detect_usb_devices,
    parse_usb_progress_line,
)


def test_build_filtered_backup_command_strict_whatsapp_only_and_no_password_in_argv(tmp_path: Path) -> None:
    cmd_inc = build_filtered_backup_command(
        tmp_path,
        udid="00008130-0011223344556677",
        include_media=True,
        incremental=True,
        encrypted=True,
    )
    assert "backup2" in cmd_inc and "backup" in cmd_inc
    assert "--full" not in cmd_inc
    assert "--udid" in cmd_inc
    assert "--only-regex" in cmd_inc
    regex_val = cmd_inc[cmd_inc.index("--only-regex") + 1]
    assert regex_val == WHATSAPP_REGEX_WITH_MEDIA
    assert "net\\.whatsapp\\.WhatsApp" in regex_val
    # Ensure no secret password flag is ever placed on CLI argv
    assert not any("password" in part.lower() for part in cmd_inc)

    cmd_full_db = build_filtered_backup_command(
        tmp_path,
        include_media=False,
        incremental=False,
    )
    assert "--full" in cmd_full_db
    assert cmd_full_db[cmd_full_db.index("--only-regex") + 1] == WHATSAPP_REGEX_DB_ONLY


def test_parse_usb_progress_line() -> None:
    st = {"percent": 0.0, "kept_bytes": 0, "kept_files": 0, "discarded_files": 0, "phase": "idle"}
    parse_usb_progress_line(
        "Transferring AppDomainGroup-group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite 42.5% kept: 12.5 MB discarded: 1480",
        st,
    )
    assert st["percent"] == 42.5
    assert st["kept_bytes"] == int(12.5 * 1024 * 1024)
    assert st["kept_files"] == 1
    assert st["discarded_files"] == 1480
    assert st["phase"] == "streaming"

    parse_usb_progress_line("CameraRollDomain/Media/DCIM/IMG_0001.JPG", st)
    assert st["discarded_files"] == 1481

    parse_usb_progress_line("Finalizing Manifest.db 99%", st)
    assert st["phase"] == "finalizing"


def test_detect_usb_devices_parses_usbmux_json() -> None:
    fake_json = json.dumps([
        {
            "UniqueDeviceID": "00008130-TESTUDID",
            "DeviceName": "Alex's iPhone",
            "ProductType": "iPhone16,2",
            "ProductVersion": "18.2",
            "ConnectionType": "USB",
        }
    ])
    fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_json, stderr="")
    with patch("whatsapp_vault.usb_sync.is_pymobiledevice3_available", return_value=True), \
         patch("whatsapp_vault.usb_sync.pymobiledevice3_executable", return_value="pymobiledevice3"), \
         patch("subprocess.run", return_value=fake_proc):
        res = detect_usb_devices()
    assert res["available"] is True
    assert len(res["devices"]) == 1
    assert res["devices"][0]["udid"] == "00008130-TESTUDID"
    assert res["devices"][0]["name"] == "Alex's iPhone"
