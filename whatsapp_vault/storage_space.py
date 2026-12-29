"""Read-only disk review. Never open message or attachment streams."""
import ctypes
import os
import shutil
import stat
from pathlib import Path

from .cloud_sync import validate_sync_folder

if os.name == "nt":
    _size = ctypes.WinDLL("kernel32", use_last_error=True).GetCompressedFileSizeW
    _size.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
    _size.restype = ctypes.c_uint32


def allocated(path, info):
    if os.name != "nt":
        return info.st_blocks * 512
    high = ctypes.c_uint32()
    ctypes.set_last_error(0)
    low = _size(str(path), ctypes.byref(high))
    if low == 0xffffffff and ctypes.get_last_error():
        raise ctypes.WinError()
    return (high.value << 32) | low


def measure(root, categories, exclude=None):
    totals = {key: [0, 0] for key in categories.values()}
    skipped = 0
    stack = [(root, None)]
    while stack:
        directory, group = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if path == exclude:
                        continue
                    key = group or categories.get(entry.name.lower(), categories["*"])
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & 0x20000000:
                            skipped += 1
                        elif stat.S_ISDIR(info.st_mode):
                            stack.append((path, key))
                        elif stat.S_ISREG(info.st_mode):
                            size = allocated(path, info)
                            totals[key][0] += size
                            totals[key][1] += info.st_size
                        else:
                            skipped += 1
                    except OSError:
                        skipped += 1
        except OSError:
            skipped += 1
    return totals, skipped


def in_onedrive(folder):
    for name in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        value = os.getenv(name)
        if value and Path(value).is_absolute() and folder.is_relative_to(Path(value).resolve()):
            return True
    return False


def destination(app):
    value = app.db.get_setting("sync_folder")
    if not value:
        return None
    folder = validate_sync_folder(app.db, Path(value))
    if not folder.is_dir():
        raise ValueError("Shared folder unavailable")
    return folder


def gib(size):
    return f"{size / 2**30:,.2f} GiB" if size >= 2**30 else f"{size / 2**20:,.2f} MiB"


def review(app):
    local = app.config.data_dir.resolve()
    unavailable = False
    try:
        folder = destination(app)
    except (OSError, ValueError, RuntimeError):
        folder = None
        unavailable = True
    lines = ["Estimated on disk  /  file size  ·  snapshot, including online-only file sizes"]
    skipped = 0
    drive = None
    if app.db.external.binding:
        if app.db.external.connected():
            drive = app.db.external.root()
        else:
            lines.append("Backup drive offline. Only internal storage can be measured.")
    for path, groups in [(local, {"usb_staging": "USB backups · keep for incremental backups",
                                 "media": "Local media", "ai-archive": "Local readable chats",
                                 "*": "Database and other local files"}),
                         (drive, {"usb_staging": "External USB backups · keep for incremental backups",
                                  "media": "External media", "*": "Drive verification files"}),
                         (folder, {"media": "Shared media", "chats": "Shared readable chats",
                                   "*": "Bundles and other shared files"})]:
        if path is None:
            continue
        totals, gaps = measure(path, groups, folder if path == local else None)
        skipped += gaps
        try:
            free = shutil.disk_usage(path).free
            lines.append(f"\n{path}  ·  {gib(free)} free")
            if free < 5 * 2**30:
                lines.append("Low space. Free room before starting another backup or sync.")
        except OSError:
            skipped += 1
            lines.append(f"\n{path}  ·  free space unknown")
        for label, (disk, logical) in totals.items():
            lines.append(f"{label}    {gib(disk)} / {gib(logical)}")
        lines.append("Total    " + " / ".join(gib(sum(values)) for values in zip(*totals.values())))
    result = {}
    if unavailable:
        lines.append("Shared folder unavailable or changed. Reconnect it and check again.")
    if skipped:
        lines.append(f"Incomplete estimate · {skipped} inaccessible or linked entries skipped.")
    result["summary"] = "\n".join(lines)
    return result
