"""Benchmark real DeviceLink handlers with synthetic input, no iPhone or vault."""
import argparse
import asyncio
import hashlib
import itertools
import struct
import tempfile
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from pymobiledevice3.services.device_link import DeviceLink
from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

from whatsapp_vault import usb_sync as usb


async def run(root, count, legacy):
    device = "TEST-DEVICE"
    folder = root / device
    for i in range(256):
        (folder / "Snapshot" / f"{i:02x}").mkdir(parents=True)
        (folder / f"{i:02x}").mkdir()
    stubs = {}
    ticks = itertools.cycle((struct.pack(">I", 1025), b"\x0c", bytes(1024), struct.pack(">I", 1), b"\0"))

    async def read(size):
        chunk = next(ticks)
        assert len(chunk) == size
        return chunk

    async def name():
        return next(names, "")

    listings = {}

    async def status(code, **kwargs):
        assert not code
        listings.update(kwargs.get("status_dict", {}))

    def preserve(path, source):
        return Mobilebackup2Service.should_preserve_backup_file(path, source, usb._matches_pick_file)

    dl = DeviceLink(None, root, preserve)
    dl._recvall, dl._prefixed_recv, dl.status_response = read, name, status
    if legacy:
        with patch.object(usb, "enable_memory_discards", return_value=None, create=True):
            usb.attach_virtual_stubs_to_device_link(dl, device, stubs)
    else:
        usb.attach_virtual_stubs_to_device_link(dl, device, stubs)
    upload = move = 0.
    for start in range(0, count, 128):
        stop = min(count, start+128)
        moves = {}
        for i in range(start, stop):
            fid = hashlib.sha1(str(i).encode()).hexdigest()
            moves[f"{device}/Snapshot/{fid[:2]}/{fid}"] = f"{device}/{fid[:2]}/{fid}"
        names = (s for path in moves for s in ("AppDomain-example/data", path))
        before = perf_counter()
        await dl._dl_handlers["DLMessageUploadFiles"](["DLMessageUploadFiles"])
        middle = perf_counter()
        await dl._dl_handlers["DLMessageMoveItems"](["DLMessageMoveItems", moves])
        upload += middle - before
        move += perf_counter() - middle
        if start % 65536 == 0:
            print(stop, round(upload, 2), round(move, 2), flush=True)
    placeholders = len(dl._discarded_files)
    before = perf_counter()
    dl.cleanup_discarded_files()
    cleanup = perf_counter() - before
    assert usb.count_virtual_stubs(stubs) == count
    assert not any(p.is_file() for p in root.rglob("*"))
    print(dict(legacy=legacy, files=count, placeholders=placeholders,
               upload=upload, move=move, cleanup=cleanup, total=upload+move+cleanup), flush=True)
    assert placeholders == (count if legacy else 0)
    if not legacy:
        # Outside the timed section, exercise retained real payloads, persist
        # the entire index and reconnect with a changed chat database.
        ids = sorted(usb._PICK_IDS)[:3]
        assert len(ids) == 3
        media = folder / "aa" / ("a" * 40)
        media.write_bytes(b"prior media")
        for round_no, changed in enumerate((ids, ids[:1]), start=1):
            if round_no == 2:
                stubs = usb.load_virtual_stubs(folder)
                assert usb.count_virtual_stubs(stubs) == count
                dl = DeviceLink(None, root, preserve)
                dl._recvall, dl._prefixed_recv, dl.status_response = read, name, status
                assert usb.attach_virtual_stubs_to_device_link(dl, device, stubs)
                for bucket in stubs:
                    listings.clear()
                    await dl.contents_of_directory(["DLContentsOfDirectory", f"{device}/{bucket}"])
                    assert all(listings[fid]["DLFileSize"] == 1024 for fid in stubs[bucket])
            data = bytes([round_no])*1024
            ticks = itertools.cycle((struct.pack(">I", 513), b"\x0c", data[:512],
                                     struct.pack(">I", 513), b"\x0c", data[512:],
                                     struct.pack(">I", 1), b"\0"))
            moves = {f"{device}/Snapshot/{fid[:2]}/{fid}": f"{device}/{fid[:2]}/{fid}" for fid in changed}
            names = (s for path in moves for s in ("AppDomainGroup-group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite", path))
            await dl.upload_files(["DLMessageUploadFiles"])
            await dl.move_items(["DLMessageMoveItems", moves])
            dl.cleanup_discarded_files()
            usb.save_virtual_stubs(folder, stubs)
            assert media.read_bytes() == b"prior media"
            for fid in ids:
                assert (folder / fid[:2] / fid).read_bytes() == bytes([round_no if fid in changed else 1])*1024
        print("Verified incremental listings, 3 retained files, 1 changed database and unchanged media.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=8192)
    parser.add_argument("--legacy", action="store_true")
    opts = parser.parse_args()
    with tempfile.TemporaryDirectory() as scratch:
        asyncio.run(run(Path(scratch), opts.count, opts.legacy))
