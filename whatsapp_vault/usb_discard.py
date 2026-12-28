"""Session-local substitutes for DeviceLink's empty skipped-file placeholders."""
from __future__ import annotations

import re
import struct
import time
from pathlib import Path

_HASH = re.compile(r"([0-9a-f]{2})/\1[0-9a-f]{38}")
_SNAPSHOT = re.compile(r"Snapshot/(?:[0-9A-Fa-f]{2}/)?[a-zA-Z0-9_-][a-zA-Z0-9_.-]*")


class _ByteCount:
    size = 0

    def write(self, chunk):
        self.size += len(chunk)
        return len(chunk)


class Snapshot:
    """Only pending names live here. The persistent index uses final file IDs."""

    def __init__(self, device, stubs):
        self.prefix = device + "/"
        self.stubs = stubs
        self.dirs = {}

    def location(self, path):
        path = path.replace("\\", "/")
        if not path.startswith(self.prefix):
            return None
        rel = path[len(self.prefix):]
        parent, _, name = rel.rpartition("/")
        if _SNAPSHOT.fullmatch(rel) and not name.endswith("."):
            return self.dirs, parent, name
        if _HASH.fullmatch(rel):
            return self.stubs, parent, name
        return None

    def forget(self, path):
        loc = self.location(path)
        if loc:
            table, parent, name = loc
            table.get(parent, {}).pop(name, None)
            if not table.get(parent):
                table.pop(parent, None)

    def remove(self, path):
        self.forget(path)
        rel = path.replace("\\", "/").rstrip("/")
        if rel in (self.prefix[:-1], self.prefix + "Snapshot"):
            self.dirs.clear()
        elif rel.startswith(self.prefix + "Snapshot/"):
            self.dirs.pop(rel[len(self.prefix):], None)

    def transfer(self, src, dst, *, copy=False, virtual_source=False):
        """Return true only if the entire operation is a virtual file transfer."""
        loc = self.location(src)
        if not loc or (loc[0] is self.stubs and not virtual_source):
            return False
        table, parent, name = loc
        meta = table.get(parent, {}).get(name)
        if meta is None:
            return False
        dest = self.location(dst)
        if not dest:
            raise ValueError("Unexpected destination for skipped backup file")
        if not copy:
            del table[parent][name]
            if not table[parent]:
                del table[parent]
        table, parent, name = dest
        table.setdefault(parent, {})[name] = meta
        return True

    def transfer_directory(self, src, dst, *, copy=False):
        """Rebase virtual children alongside the driver's real directory operation."""
        src = src.replace("\\", "/").rstrip("/")
        if not src.startswith(self.prefix + "Snapshot"):
            return
        rel = src[len(self.prefix):]
        for parent in list(self.dirs):
            if parent != rel and not parent.startswith(rel + "/"):
                continue
            target = dst.rstrip("/\\") + parent[len(rel):]
            for name in list(self.dirs[parent]):
                self.transfer(self.prefix + parent + "/" + name, target + "/" + name, copy=copy)


def enable_memory_discards(dl, device, stubs, resolve, timing, on_saved=None):
    """Use the bundled driver's streaming reader. Older drivers keep their own handlers."""
    handlers = getattr(dl, "_dl_handlers", None)
    if (not device or not isinstance(handlers, dict) or "DLMessageUploadFiles" not in handlers
            or not all(callable(getattr(dl, attr, None)) for attr in
                       ("_prefixed_recv", "_recvall", "_consume_file_transfer", "preserve_file",
                        "cleanup_discarded_files", "status_response"))
            or not hasattr(dl, "_discarded_files") or not hasattr(dl, "post_file_receive")):
        return None

    snapshot = Snapshot(device, stubs)

    async def upload(_message):
        skipped = 0
        while source := await dl._prefixed_recv():
            path = await dl._prefixed_recv()
            size = struct.unpack(">I", await dl._recvall(4))[0] - 1
            code = (await dl._recvall(1))[0]
            if size < 0:
                raise ValueError("Invalid USB file frame")
            keep = dl.preserve_file(path, source)
            loc = None if keep else snapshot.location(path)
            if keep:
                snapshot.forget(path)
                dl._discarded_files.discard(Path(path))
                with resolve(dl.root_path, path).open("wb") as output:
                    size, code = await dl._consume_file_transfer(size, code, output)
                    written = output.tell()
            elif loc:
                counter = _ByteCount()
                size, code = await dl._consume_file_transfer(size, code, counter)
            else:
                # Retain the driver's behavior for unfamiliar layouts, including
                # its path validation and tracking of real placeholder moves.
                target = resolve(dl.root_path, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
                dl._discarded_files.add(Path(path))
                size, code = await dl._consume_file_transfer(size, code)
            if size < 0:
                raise ValueError("Invalid USB transfer length")
            if code == 0x0B:  # CODE_ERROR_REMOTE, then the error payload
                await dl._recvall(size)
                if keep:
                    raise OSError("iPhone did not finish sending a required backup file")
                continue
            if code != 0 or size:
                raise ValueError("Unexpected USB file transfer status")
            if keep and on_saved:
                on_saved(written)
            if loc:
                table, parent, name = loc
                table.setdefault(parent, {})[name] = {"size": counter.size, "mtime": time.time()}
                skipped += 1
            if dl.post_file_receive is not None:
                dl.post_file_receive(path, source)
        if timing:
            timing("memory_skips", skipped)
        await dl.status_response(0)

    dl.upload_files = handlers["DLMessageUploadFiles"] = upload
    return snapshot
