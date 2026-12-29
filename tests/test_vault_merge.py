"""Two synthetic PCs. Never use an installed profile or a cloud provider."""

from contextlib import closing
import hashlib
import shutil
from unittest.mock import patch

import pytest

from whatsapp_vault import cloud_sync as sync
from checks import vault_merge as merge
from whatsapp_vault.db import VaultDB


def tree(root):
    return {
        f.relative_to(root): hashlib.sha256(f.read_bytes()).digest() for f in root.rglob("*") if f.is_file()
    }


@pytest.fixture
def pair(tmp_path):
    drive = tmp_path / "My Drive"
    first = drive / "Whatsapp_Vault"
    second = drive / "Whatsapp Backup" / "Vault Sync"
    for folder in (first, second, tmp_path / "recovery", tmp_path / "new"):
        folder.mkdir(parents=True)
    with closing(VaultDB(tmp_path / "local" / "vault.db")) as db:
        for i, folder in enumerate((first, second)):
            with closing(VaultDB(tmp_path / f"pc{i}" / "vault.db")) as source:
                sync.connect_beta(source, str(folder))
                stored = source.media_store.store_bytes(f"synthetic {i}".encode(), original_name="test.jpg")
                source.register_media(stored)
                for n in range(4):
                    source.insert_message(
                        chat_jid="sample@g.us",
                        external_id=f"m{n}",
                        body=f"Message {n}",
                        timestamp=100 + n + (i if n == 2 else 0),
                        reply_to_external_id=f"m{i}" if n == 3 else None,
                        media_sha256=stored.sha256 if i == n else None,
                    )
                source.insert_message(chat_jid="sample@g.us", external_id=f"only{i}", timestamp=200 + i)
                sync.sync_with_shared_folder(source, folder)
        sync.connect_beta(db, str(second))
        sync.sync_with_shared_folder(db, second)
        (db.db_path.parent / "usb_staging").mkdir()
        (db.db_path.parent / "usb_staging" / "test").write_bytes(b"synthetic baseline")
        yield db, first, second


def compare(pair):
    db, first, second = pair
    return merge.preview(db, first, second, lambda stage: None)


def test_verified_trial_and_resume(pair, tmp_path):
    db, a, b = pair
    before = [tree(root) for root in (a, b)]
    assert set(merge.discover(db)) == {str(a), str(b)}
    session = merge.MergeSession()
    result = session.run(db, dict(action="preview", first=str(a), second=str(b)))
    assert "First only 1" in result["summary"] and "Shared 4" in result["summary"]
    assert "2 differing media links" in result["summary"]
    assert "1 timestamp" in result["summary"] and "1 reply" in result["summary"]
    assert result["next"] == "trial"
    result = session.run(
        db, dict(action="trial", review=result["review"], confirm=True, path=tmp_path / "recovery")
    )
    assert result["next"] == "publish"
    (job,) = (tmp_path / "recovery").iterdir()
    assert tree(job / "First") == before[0] and tree(job / "Second") == before[1]
    assert (job / "Local" / "usb_staging" / "test").read_bytes() == b"synthetic baseline"
    assert next((job / "Trial" / "Chats").glob("*/index.json")).is_file()
    with closing(VaultDB(job / "Local" / "vault.db")) as restored:
        assert restored.check_integrity()["ok"]
        assert restored.get_setting("sync_folder") == str(b)
    new = tmp_path / "new"
    result = session.run(db, dict(action="publish", review=result["review"], confirm=True, path=new))
    assert "Neither PC" in result["summary"]
    assert {p.name for p in new.iterdir()} == {"bundles", "media", sync.MARKER}
    assert len({sync.read_identity(p) for p in (new, a, b)}) == 3
    assert db.get_setting("sync_folder") == str(b)
    assert [tree(p) for p in (a, b)] == before
    with closing(VaultDB(tmp_path / "fresh" / "vault.db")) as other:
        sync.connect_beta(other, str(new))
        assert sync.sync_with_shared_folder(other, new).messages_pulled == 6
        assert other.check_integrity()["ok"] and len(other.selected_originals()) == 2
        assert sync.sync_with_shared_folder(other, new).messages_pulled == 0
        sync.connect_beta(db, str(new), reviewed=sync.inspect_destination(db, str(new)))
        sync.sync_with_shared_folder(db, new)
        assert db.check_integrity()["ok"] and len(db.selected_originals()) == 2
        db.insert_message(chat_jid="sample@g.us", external_id="after", timestamp=300)
        assert sync.sync_with_shared_folder(db, new).messages_pushed == 1
        assert sync.sync_with_shared_folder(other, new).messages_pulled == 1
        assert sync.sync_with_shared_folder(other, new).messages_pulled == 0
        assert tree(db.db_path.parent / "usb_staging") == tree(job / "Local" / "usb_staging")


def test_stale_or_unapproved(pair, tmp_path):
    db, a, b = pair
    s = merge.MergeSession()
    p = s.run(db, dict(action="preview", first=a, second=b))
    with pytest.raises(ValueError):
        s.run(db, dict(action="trial", review=p["review"], path=tmp_path / "recovery"))
    with pytest.raises(ValueError):
        s.run(db, dict(action="publish", review=p["review"], confirm=True, path=tmp_path / "new"))
    plan = compare(pair)
    (b / sync.MARKER).write_text("f" * 32)
    with pytest.raises(ValueError, match="changed"):
        merge.rehearse(db, plan, tmp_path / "recovery", print)
    assert not list((tmp_path / "recovery").iterdir())


@pytest.mark.parametrize("issue", ["missing", "corrupt", "space", "cloud", "link"])
def test_fail_closed(pair, tmp_path, issue):
    db, a, b = pair
    media = next(p for p in (a / "media").rglob("*") if p.is_file())
    if issue == "missing":
        media.unlink()
    if issue == "corrupt":
        media.write_bytes(b"bad")
    if issue == "link":
        try:
            (b / "redirect").symlink_to(a, target_is_directory=True)
        except OSError:
            pytest.skip("Symlinks unavailable")
    plan = compare(pair)
    parent = a.parent if issue == "cloud" else tmp_path / "recovery"
    with patch.object(shutil, "disk_usage") as usage:
        usage.return_value.free = 1 if issue == "space" else 10**11
        with pytest.raises(ValueError):
            merge.rehearse(db, plan, parent, lambda stage: None)
    assert db.get_setting("sync_folder") == str(b)


def test_conflicting_content_and_unknown_keys(pair):
    db, a, b = pair
    with closing(VaultDB(a.parent.parent / "extra" / "vault.db")) as source:
        sync.connect_beta(source, str(a))
        source.insert_message(chat_jid="sample@g.us", external_id="m3", body="other", timestamp=103)
        source.insert_message(chat_jid="sample@g.us", timestamp=500)
        sync.push_to_shared_folder(source, a)
    plan = compare(pair)
    assert plan.blocked and "1 conflicting" in plan.summary and "1 rows without" in plan.summary


def test_no_partial_publication(pair, tmp_path):
    db, a, b = pair
    plan = compare(pair)
    job, manifest = merge.rehearse(db, plan, tmp_path / "recovery", lambda stage: None)
    target = tmp_path / "new"
    with pytest.raises(ValueError):
        merge.publish(db, plan, job, manifest, a, print)
    (job / "Trial" / next(iter(manifest))).write_bytes(b"tampered")
    with pytest.raises(ValueError):
        merge.publish(db, plan, job, manifest, target, print)
    assert not (target / sync.MARKER).exists()


def test_separate_local_recovery(pair, tmp_path):
    db, a, b = pair
    s = merge.MergeSession()
    request = dict(action="backup", path=tmp_path / "recovery")
    with pytest.raises(ValueError):
        s.run(db, request)
    s.run(db, dict(request, confirm=True))
    (job,) = (tmp_path / "recovery").iterdir()
    assert (job / "recovery-sha256.json").is_file()
    assert (job / "Local" / "vault.db").is_file() and not (job / "First").exists()
    (job / "inside").mkdir()
    with pytest.raises(ValueError, match="private recovery"):
        sync.inspect_destination(db, str(job / "inside"))


def test_original_content_and_trial_expiry(pair, tmp_path):
    db, a, b = pair
    s = merge.MergeSession()
    result = s.run(db, dict(action="preview", first=a, second=b))
    trial = dict(action="trial", path=tmp_path / "recovery", review=result["review"], confirm=True)
    with (
        patch.object(merge.time, "monotonic", return_value=10**12),
        pytest.raises(ValueError, match="expired"),
    ):
        s.run(db, trial)
    assert not list((tmp_path / "recovery").iterdir())
    next(p for p in (db.db_path.parent / "media").rglob("*") if p.is_file()).write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="damaged local"):
        s.run(db, dict(action="backup", path=trial["path"], confirm=True))
