"""Tests for Conflict-Free Multi-PC Shared Folder Sync (Home PC <-> Office PC)."""

from __future__ import annotations

from pathlib import Path

from whatsapp_vault.cloud_sync import get_cloud_sync_status, sync_with_shared_folder
from whatsapp_vault.db import VaultDB


def test_two_pcs_conflict_free_sync_with_media_and_overlap(tmp_path: Path) -> None:
    shared_drive = tmp_path / "GoogleDrive_WhatsAppVaultSync"
    shared_drive.mkdir()

    # Two independent PCs, each with its own strictly local SQLite WAL database
    pc_a = VaultDB(tmp_path / "home_pc" / "vault.db")
    pc_b = VaultDB(tmp_path / "office_pc" / "vault.db")
    pc_a.set_setting("machine_id", "home-pc")
    pc_b.set_setting("machine_id", "office-pc")
    pc_a.set_setting("sync_folder", str(shared_drive))
    pc_b.set_setting("sync_folder", str(shared_drive))

    try:
        # PC A imports Chat A with an attached photo + one overlapping message
        photo_a = pc_a.media_store.store_bytes(b"\x89PNG\r\n\x1a\nHOME-PHOTO", original_name="home.png", mime_type="image/png")
        pc_a.register_media(photo_a)
        pc_a.insert_message(
            chat_jid="15551112222@s.whatsapp.net",
            chat_title="Taylor",
            external_id="MSG-A1",
            sender_name="Taylor",
            from_me=False,
            timestamp=1735200000.0,
            body="Home PC message with photo",
            message_type="image",
            media_sha256=photo_a.sha256,
            source="ios_usb",
        )
        pc_a.insert_message(
            chat_jid="15559990000@s.whatsapp.net",
            chat_title="Shared Overlap",
            external_id="MSG-SHARED-1",
            sender_name="Alex",
            from_me=False,
            timestamp=1735200100.0,
            body="Same message imported independently on both PCs",
            source="ios_usb",
        )

        # PC A syncs -> writes immutable .json.gz bundle + media blob, NEVER copies vault.db into shared_drive
        rep_a1 = sync_with_shared_folder(pc_a, shared_drive)
        assert rep_a1.messages_pushed == 2
        assert rep_a1.media_pushed == 1
        assert rep_a1.bundle_pushed is not None
        assert not (shared_drive / "vault.db").exists()
        assert (shared_drive / "bundles" / f"{rep_a1.bundle_pushed}.json.gz").is_file()
        assert (shared_drive / "media" / photo_a.rel_path).is_file()
        assert (shared_drive / "ai-archive" / "INDEX.md").is_file()

        # PC B imports Chat B with its own media + the exact same overlapping message
        photo_b = pc_b.media_store.store_bytes(b"\x89PNG\r\n\x1a\nOFFICE-PHOTO", original_name="office.png", mime_type="image/png")
        pc_b.register_media(photo_b)
        pc_b.insert_message(
            chat_jid="15553334444@s.whatsapp.net",
            chat_title="Work Team",
            is_group=True,
            external_id="MSG-B1",
            sender_name="Sam",
            from_me=False,
            timestamp=1735200200.0,
            body="Office PC group update",
            message_type="image",
            media_sha256=photo_b.sha256,
            source="ios_usb",
        )
        pc_b.insert_message(
            chat_jid="15559990000@s.whatsapp.net",
            chat_title="Shared Overlap",
            external_id="MSG-SHARED-1",
            sender_name="Alex",
            from_me=False,
            timestamp=1735200100.0,
            body="Same message imported independently on both PCs",
            source="ios_usb",
        )

        # PC B syncs -> pulls PC A's bundle (deduplicating MSG-SHARED-1!) & pushes its own bundle
        rep_b1 = sync_with_shared_folder(pc_b, shared_drive)
        assert rep_b1.bundles_pulled == 1
        assert rep_b1.messages_pulled == 1  # MSG-A1 added, MSG-SHARED-1 deduplicated!
        assert rep_b1.media_pulled == 1
        assert rep_b1.messages_pushed == 2
        assert rep_b1.media_pushed == 1

        # PC A syncs again -> pulls PC B's bundle
        rep_a2 = sync_with_shared_folder(pc_a, shared_drive)
        assert rep_a2.bundles_pulled == 1
        assert rep_a2.messages_pulled == 1  # MSG-B1 added, MSG-SHARED-1 deduplicated!
        assert rep_a2.media_pulled == 1
        assert rep_a2.messages_pushed == 0  # Zero ping-pong!

        # Both PCs must now have 100% identical merged chats, messages, and media!
        stats_a = pc_a.get_stats()
        stats_b = pc_b.get_stats()
        assert stats_a["chats_count"] == stats_b["chats_count"] == 3
        assert stats_a["messages_count"] == stats_b["messages_count"] == 3
        assert stats_a["media_count"] == stats_b["media_count"] == 2

        # Both PCs pass full SHA-256 media integrity checks
        assert pc_a.check_integrity()["ok"] is True
        assert pc_b.check_integrity()["ok"] is True

        # Status shows 0 pending remote bundles and 0 unpushed messages on both
        st_a = get_cloud_sync_status(pc_a)
        assert st_a["pending_remote_bundles"] == 0
        assert st_a["unpushed_messages"] == 0
        assert st_a["remote_bundles"] == 2
    finally:
        pc_a.close()
        pc_b.close()
