"""Exercise the same DeviceLink message dispatch used by an iPhone without a device."""
import asyncio
import struct
from types import SimpleNamespace

import pytest

from whatsapp_vault import usb_sync as usb


A, B, C = "a" * 40, "a" * 39 + "b", "c" * 40
STAGE = "PHONE/Snapshot/"
FINAL = "PHONE/aa/"


def link(root, stubs):
    dl = SimpleNamespace(
        root_path=root, _dl_handlers={"DLMessageUploadFiles": None}, _discarded_files=set(),
        cleanup_discarded_files=lambda: None, post_file_receive=None,
        preserve_file=lambda path, source: source == "kept",
        saved=[], responses=[], disk_moves=[], progress=[], receipts=[], metrics=[],
    )
    dl.post_file_receive = lambda *pair: dl.receipts.append(pair)

    async def receive():
        return next(dl.names, "")

    async def read(n):
        chunk = next(dl.frames)
        assert len(chunk) == n
        return chunk

    async def consume(size, code, output=None):
        while code == 12:
            chunk = await read(size)
            if output is not None:
                output.write(chunk)
            size, code = len(dl.frames_next), dl.end_code
        return size, code

    async def status(code, status_dict=None):
        assert code == 0
        dl.responses.append(status_dict)

    async def move(message):
        for src, dst in message[1].items():
            dl.disk_moves.append(src)
            (root / dst).parent.mkdir(exist_ok=True, parents=True)
            (root / src).replace(root / dst)
            dl.post_file_receive(dst, src)
        await status(0)

    def send(cmd, *args):
        asyncio.run(dl._dl_handlers[cmd]([cmd, *args]))
        return dl.responses[-1]

    def upload(*items, end=0):
        dl.names = iter(value for source, path, data in items for value in (source, path))
        dl.end_code = end
        dl.frames_next = b"error" if end == 11 else b""
        dl.frames = iter(chunk for _, _, data in items for chunk in
                         (struct.pack(">I", len(data)+1), b"\x0c", data, *([b"error"] if end == 11 else [])))
        send("DLMessageUploadFiles")

    dl._prefixed_recv, dl._recvall, dl._consume_file_transfer = receive, read, consume
    dl.status_response, dl.move_items = status, move
    dl.upload, dl.send = upload, send
    assert usb.attach_virtual_stubs_to_device_link(
        dl, "PHONE", stubs, lambda *args: dl.progress.append(args), lambda *args: dl.metrics.append(args), dl.saved.append
    )
    return dl


def test_full_then_incremental_mixed_files(tmp_path):
    folder = tmp_path / "PHONE"
    (folder / "Snapshot").mkdir(parents=True)
    stubs = {}
    dl = link(tmp_path, stubs)
    pending = set()
    usb._track_pick_receipts(dl, pending)
    writes = []
    usb._guard_device_writes(dl, lambda: writes.append(True))
    dl.upload(("other", STAGE+"aa/"+A, b"data"), ("kept", STAGE+"1", b"chat"),
              ("other", STAGE+"2", b"more"))
    assert writes and not pending and not dl._discarded_files
    assert not (folder / "Snapshot/aa").exists()
    assert not (folder / "Snapshot/2").exists()
    assert dl.send("DLContentsOfDirectory", STAGE)["aa"]["DLFileType"] == "DLFileTypeDirectory"
    assert dl.send("DLContentsOfDirectory", STAGE+"aa")[A]["DLFileSize"] == 4
    dl.send("DLMessageMoveItems", {STAGE+"aa/"+A: FINAL+A, STAGE+"1": FINAL+B})
    dl.send("DLMessageMoveItems", {STAGE+"2": "PHONE/cc/"+C})
    assert dl.disk_moves == [STAGE+"1"]
    assert len(dl.receipts) == 6
    assert dl.saved == [4]  # Only the closed, kept file. No skips or moves.
    assert ("memory_skips", 2) in dl.metrics
    assert dl.progress[-1][0] == "moving" and "Processed 3 " in dl.progress[-1][1]
    assert not (tmp_path / (FINAL+A)).exists()
    dl.cleanup_discarded_files()
    assert usb.count_virtual_stubs(stubs) == 2
    usb.save_virtual_stubs(folder, stubs)
    saved = usb.load_virtual_stubs(folder)
    assert saved == stubs

    # The next phone sees the on-disk database plus the prior virtual index.
    inc = link(tmp_path, saved)
    assert set(inc.send("DLContentsOfDirectory", FINAL)) == {A, B}
    assert inc.send("DLContentsOfDirectory", FINAL)[A]["DLFileSize"] == 4
    inc.upload(("other", STAGE+"3", b"changed"))
    inc.send("DLMessageMoveItems", {STAGE+"3": FINAL+A})
    assert inc.send("DLContentsOfDirectory", FINAL)[A]["DLFileSize"] == 7
    inc.send("DLMessageRemoveItems", ["PHONE/cc/"+C])
    inc.cleanup_discarded_files()
    assert list(saved) == ["aa"]
    assert (tmp_path / (FINAL+B)).read_bytes() == b"chat"
    assert inc.disk_moves == []


def test_direct_hash_copy_remove_and_replacement(tmp_path):
    (tmp_path / FINAL).mkdir(parents=True)
    stubs = {}
    dl = link(tmp_path, stubs)
    dl.upload(("other", FINAL+A, b"data"), ("other", STAGE+"12", b"extra"))
    assert not (tmp_path / (FINAL+A)).exists()
    dl.send("DLMessageCopyItem", STAGE+"12", FINAL+B)
    dl.send("DLMessageRemoveItems", [STAGE+"12"])
    assert not dl.send("DLContentsOfDirectory", STAGE)
    assert stubs["aa"][B]["size"] == 5
    dl.upload(("kept", FINAL+A, b"real"))
    dl.cleanup_discarded_files()
    assert (tmp_path / (FINAL+A)).read_bytes() == b"real"
    assert set(stubs["aa"]) == {B}


def test_restage_prior_virtual_file_and_move_mixed_bucket(tmp_path):
    (tmp_path / "PHONE/Snapshot/aa").mkdir(parents=True)
    stubs = {"cc": {C: {"size": 17, "mtime": 10}}}
    dl = link(tmp_path, stubs)
    dl.send("DLMessageMoveItems", {"PHONE/cc/"+C: STAGE+"aa/"+A})
    assert "cc" not in stubs
    assert dl.send("DLContentsOfDirectory", STAGE+"aa")[A]["DLFileSize"] == 17
    dl.upload(("kept", STAGE+"aa/"+B, b"database"))
    dl.send("DLMessageMoveItems", {STAGE+"aa": "PHONE/aa"})
    assert dl.disk_moves == [STAGE+"aa"]
    assert stubs["aa"][A]["size"] == 17
    assert (tmp_path / (FINAL+B)).read_bytes() == b"database"


def test_failed_upload_never_confirmed_or_indexed(tmp_path):
    (tmp_path / "PHONE/Snapshot").mkdir(parents=True)
    stubs = {}
    dl = link(tmp_path, stubs)
    pending = set()
    usb._track_pick_receipts(dl, pending)
    dl.upload(("other", FINAL+A, b"partial"), end=11)
    assert not stubs and not dl.receipts
    with pytest.raises(OSError):
        dl.upload(("kept", STAGE+"1", b"partial"), end=11)
    assert not dl.saved
    assert pending == {(STAGE+"1", "kept")} and not dl.receipts
    with pytest.raises(ValueError):
        dl.upload(("other", STAGE+"2", b"partial"), end=9)
    assert not dl.send("DLContentsOfDirectory", STAGE).get("2")


def test_reject_escape_without_acknowledging(tmp_path):
    dl = link(tmp_path, {})
    with pytest.raises(Exception):
        dl.upload(("other", "PHONE/../../escape", b"data"))
    assert not dl.responses
    dl.upload(("other", STAGE+"12", b"data"))
    with pytest.raises(ValueError):
        dl.send("DLMessageMoveItems", {STAGE+"12": "../escape"})
    assert len(dl.responses) == 1
