"""Check a disposable installation with its own runtime, before and after reinstall."""

import argparse
import inspect
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import whatsapp_vault
from whatsapp_vault.ai_archive import build_ai_archive, create_ai_folder
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp
from whatsapp_vault.usb_automation import WindowsPassword


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("seed", "verify"))
    parser.add_argument("root", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    root = args.root.resolve()
    package = Path(whatsapp_vault.__file__).resolve().parent
    assert package == root / "whatsapp_vault", "Expected the installed package"
    assert whatsapp_vault.__version__ == args.version
    for asset in ("index.html", "app.js", "styles.css", "icon.svg"):
        assert (package / "web" / asset).is_file()

    from whatsapp_vault.onedrive import Client
    from whatsapp_vault.db import VaultDB
    with TemporaryDirectory() as temp, closing(VaultDB(Path(temp) / "vault.db")) as test_db:
        client = Client(test_db, setup=True)
        client.call("config", "create", "vault", "local")
        assert b"[vault]" not in client.config.read_bytes()
        assert b"vault:" in Client(test_db).call("listremotes")
        source = Path(temp) / "source"
        source.mkdir()
        (source / "test.txt").write_bytes(b"sample")
        target = Path(temp) / "destination"
        client.call("copy", str(source), str(target), "--files-from-raw", "-", "--checksum",
                    "--immutable", "--no-update-modtime", data=b"test.txt\n")
        assert (target / "test.txt").read_bytes() == b"sample"

    from whatsapp_vault.voice_preview import voice_wav
    import av
    assert callable(voice_wav) and av.Codec("opus", "r").is_decoder
    # The picker must be able to filter before saving any backup payloads.
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

    assert "filter_callback" in inspect.signature(Mobilebackup2Service.backup).parameters
    page = (package / "web" / "index.html").read_text(encoding="utf-8")
    for control in ("pick-usb-start", "staged-media-plan", "local-media-confirm", "pick-preview-previous", "pick-retry"):
        assert f'id="{control}"' in page
    assert 'id="staged-originals-find"' in page
    assert 'id="ai-refresh-btn"' in page and (package / "archive_reuse.py").is_file()
    for module in ("picker_refresh.py", "picker_validation.py", "original_sources.py", "original_matching.py"):
        assert (package / module).is_file()
    # Exercise the bundled pywin32 under an isolated, disposable credential target.
    with TemporaryDirectory() as temp:
        credentials = WindowsPassword(Path(temp))
        assert credentials.read() is None
        sample = dict(udid="SAMPLE", password="sample-only", enabled=False, include_media=False)
        try:
            credentials.write(sample)
            assert credentials.read() == sample
        finally:
            credentials.forget()
        assert credentials.read() is None
    root = root / "SyntheticProfile"
    config = VaultConfig(data_dir=root, open_browser=False)
    if config.db_path.exists() != (args.stage == "verify"):
        raise RuntimeError("Expected a fresh test directory on install and the original database on reinstall")
    with closing(VaultApp(config)) as app:
        db = app.db
        if args.stage == "seed":
            media = app.media_store.store_bytes(b"synthetic attachment", original_name="sample.txt")
            db.register_media(media)
            db.insert_message(chat_jid="sample@g.us", timestamp=1736942400, body="preserved",
                              media_sha256=media.sha256)
            db.set_sync_filter(mode="selected", allowed_chat_ids=[])
        assert db.get_effective_sync_chat_ids() == set()
        hits = db.search_messages("preserved")
        assert len(hits) == 1
        stored = db.get_media(hits[0]["media_sha256"])
        assert stored and app.media_store.verify_file(stored["rel_path"], stored["sha256"])
        assert db.check_integrity()["ok"]
        report = build_ai_archive(db, app.ai_archive_dir)
        assert report.messages_indexed == 0  # The selected scope is empty.
        assert report.messages_reused == 0
        assert build_ai_archive(db, app.ai_archive_dir).files_written == 0
        if args.stage == "seed":
            db.set_sync_filter(mode="selected", allowed_chat_ids=[hits[0]["chat_id"]])
            create_ai_folder(db, include_media=True)
            db.set_sync_filter(mode="selected", allowed_chat_ids=[])
        folder, = (root / "AI Folders").glob("Vault-*")
        assert (folder / "CLAUDE.md").is_file()
        assert (folder / "media" / stored["rel_path"]).read_bytes() == b"synthetic attachment"
        assert "preserved" in next(folder.glob("Chats/*/2025-01.md")).read_text(encoding="utf-8")
    print(f"Installed vault {args.stage} passed for {args.version}")


if __name__ == "__main__":
    main()
