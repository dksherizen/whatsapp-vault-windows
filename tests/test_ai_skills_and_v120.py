"""Tests for v1.2.0 AI Skills generator, auto-written AI-SKILLS/, and safe open-folder endpoint."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from whatsapp_vault import __version__
from whatsapp_vault.ai_archive import MESSAGE_CSV_COLUMNS, build_ai_archive
from whatsapp_vault.ai_skills import (
    build_skill_download,
    list_ai_skills,
    render_backup_brain_skill_md,
    render_chatgpt_instructions_md,
    render_claude_skill_zip,
    render_universal_skill_md,
)
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB
from whatsapp_vault.server import VaultApp, VaultHTTPServer


def _req(url: str, *, method: str = "GET", headers: dict | None = None, data: bytes | None = None):
    r = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_version_matches_installer_and_icons_exist() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    expected = (repo_root / "version.txt").read_text(encoding="utf-8").strip()
    assert __version__ == expected
    installer = (repo_root / "installer" / "WhatsAppVault.nsi").read_text(encoding="utf-8")
    assert f'!define APP_VERSION "{expected}"' in installer
    assert (repo_root / "whatsapp_vault" / "web" / "icon.svg").is_file()
    assert (repo_root / "whatsapp_vault" / "web" / "favicon.svg").is_file()
    ico = repo_root / "installer" / "whatsapp-vault.ico"
    assert ico.is_file() and ico.stat().st_size > 1000


def test_ai_skills_generators_include_real_path_and_schema() -> None:
    sample_path = r"C:\Users\Example\AppData\Local\WhatsAppVault\ai-archive"

    # 1. Claude skill ZIP contains SKILL.md (with YAML frontmatter) + SCHEMA.md
    claude_zip_bytes = render_claude_skill_zip(sample_path)
    with zipfile.ZipFile(io.BytesIO(claude_zip_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "whatsapp-vault/SKILL.md" in names
        assert "whatsapp-vault/SCHEMA.md" in names
        skill_md = zf.read("whatsapp-vault/SKILL.md").decode("utf-8")
        schema_md = zf.read("whatsapp-vault/SCHEMA.md").decode("utf-8")

    assert skill_md.startswith("---\nname: whatsapp-vault-reader\ndescription:")
    assert sample_path in skill_md
    assert "INDEX.md" in skill_md
    assert "media_ai_text" in skill_md
    for col in MESSAGE_CSV_COLUMNS:
        assert col in skill_md, f"Missing column {col} in Claude SKILL.md"
        assert col in schema_md, f"Missing column {col} in Claude SCHEMA.md"

    # 2. ChatGPT Project instructions
    cgpt = render_chatgpt_instructions_md(sample_path)
    assert sample_path in cgpt
    assert "INDEX.md" in cgpt
    assert "media_ai_text" in cgpt
    for col in MESSAGE_CSV_COLUMNS:
        assert col in cgpt

    # 3. Backup Brain skill
    bb = render_backup_brain_skill_md(sample_path)
    assert bb.startswith("---\nname: whatsapp-vault-reader\n")
    assert sample_path in bb
    assert "INDEX.md" in bb
    assert "media_ai_text" in bb
    for col in MESSAGE_CSV_COLUMNS:
        assert col in bb

    # 4. Universal SKILL.md
    uni = render_universal_skill_md(sample_path)
    assert uni.startswith("---\nname: whatsapp-vault-reader\n")
    assert sample_path in uni
    assert "INDEX.md" in uni
    assert "media_ai_text" in uni

    # 5. list_ai_skills & build_skill_download
    listing = list_ai_skills(sample_path)
    assert listing["archive_path"] == sample_path
    assert [s["id"] for s in listing["skills"]] == ["claude", "chatgpt", "backup-brain", "universal"]
    for t in ("claude", "chatgpt", "backup-brain", "universal", "all-zip"):
        data, ctype, fname = build_skill_download(t, sample_path)
        assert len(data) > 200
        assert ctype and fname


def test_build_ai_archive_auto_writes_ai_skills_and_stays_incremental(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    ai_dir = tmp_path / "ai-archive"
    try:
        db.insert_message(
            chat_jid="15551112222@s.whatsapp.net",
            chat_title="Ops Team",
            external_id="MSG-1",
            sender_name="Sarah",
            from_me=False,
            timestamp=1736942400.0,
            body="Confirmed for 9 AM tomorrow.",
            source="ios_usb",
        )
        rep1 = build_ai_archive(db, ai_dir, full_rebuild=False)
        assert rep1.files_written > 0

        skills_dir = ai_dir / "AI-SKILLS"
        assert (skills_dir / "SKILL.md").is_file()
        assert (skills_dir / "chatgpt-instructions.md").is_file()
        assert (skills_dir / "backup-brain-skill.md").is_file()

        skill_text = (skills_dir / "SKILL.md").read_text(encoding="utf-8")
        assert str(ai_dir.resolve()) in skill_text
        assert "media_ai_text" in skill_text

        # Second incremental run writes 0 files
        rep2 = build_ai_archive(db, ai_dir, full_rebuild=False)
        assert rep2.files_written == 0
    finally:
        db.close()


def test_server_ai_skills_and_open_folder_endpoints(tmp_path: Path) -> None:
    cfg = VaultConfig(data_dir=tmp_path / "vault_data", host="127.0.0.1", port=0, open_browser=False)
    app = VaultApp(cfg, token="v120-test-token")
    srv = VaultHTTPServer(app, host="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{srv.bound_port}"
    auth = {"X-Vault-Token": "v120-test-token"}

    try:
        # 1. GET /api/ai-skills
        st, _, raw = _req(f"{base}/api/ai-skills", headers=auth)
        assert st == 200
        payload = json.loads(raw)
        assert str(cfg.data_dir / "ai-archive") == payload["archive_path"]
        assert len(payload["skills"]) == 4

        # 2. GET /api/ai-skills/download for every valid target
        expected_files = {
            "claude": "whatsapp-vault-claude-skill.zip",
            "chatgpt": "whatsapp-vault-chatgpt-project-instructions.md",
            "backup-brain": "whatsapp-vault-backup-brain-skill.md",
            "universal": "SKILL.md",
            "all-zip": "whatsapp-vault-ai-skills-bundle.zip",
        }
        for target, fname in expected_files.items():
            st, hdrs, data = _req(f"{base}/api/ai-skills/download?target={target}", headers=auth)
            assert st == 200
            cd = hdrs.get("Content-Disposition", "")
            assert fname in cd, f"Expected {fname} in {cd}"
            if target in ("claude", "all-zip"):
                with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                    assert len(zf.namelist()) >= 2
            else:
                text = data.decode("utf-8")
                assert "INDEX.md" in text and "media_ai_text" in text

        # 3. Invalid skill target -> 400
        st, _, _ = _req(f"{base}/api/ai-skills/download?target=unknown-ai", headers=auth)
        assert st == 400
        st, _, _ = _req(f"{base}/api/ai-skills/download", headers=auth)
        assert st == 400

        # 4. POST /api/system/open-folder with valid vault targets -> 200
        for key in ("data_dir", "ai_archive", "media", "usb_staging"):
            st, _, raw = _req(
                f"{base}/api/system/open-folder",
                method="POST",
                headers={**auth, "Content-Type": "application/json"},
                data=json.dumps({"target": key}).encode("utf-8"),
            )
            assert st == 200
            body = json.loads(raw)
            assert body["ok"] is True
            assert Path(body["path"]).is_dir()

        # 5. Unconfigured cloud_sync_dir -> 400
        st, _, _ = _req(
            f"{base}/api/system/open-folder",
            method="POST",
            headers={**auth, "Content-Type": "application/json"},
            data=json.dumps({"target": "cloud_sync_dir"}).encode("utf-8"),
        )
        assert st == 400

        # 6. Arbitrary path or unknown target -> 400 (strict security boundary!)
        for bad_payload in (
            {"target": "/etc/passwd"},
            {"target": "C:\\Windows\\System32"},
            {"path": str(tmp_path)},
            {"target": "../.."},
            {},
        ):
            st, _, _ = _req(
                f"{base}/api/system/open-folder",
                method="POST",
                headers={**auth, "Content-Type": "application/json"},
                data=json.dumps(bad_payload).encode("utf-8"),
            )
            assert st == 400, f"Expected 400 for {bad_payload}, got {st}"

        # 7. Static icon.svg served cleanly
        st, hdrs, data = _req(f"{base}/static/icon.svg", headers=auth)
        assert st == 200
        assert "image/svg+xml" in hdrs.get("Content-Type", "")
        assert b"<svg" in data
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()
