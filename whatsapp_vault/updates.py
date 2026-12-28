"""User-initiated Windows updates from the public Vault release channel."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__

REPO = "dksherizen/whatsapp-vault-windows"
RELEASES = f"https://github.com/{REPO}/releases"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
MAX_BYTES = 512 * 1024 * 1024


class UpdateError(RuntimeError):
    pass


def numbers(version):
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,6})(?:\.(?:0|[1-9][0-9]{0,6})){2}", version):
        raise UpdateError("The release version is invalid.")
    return tuple(map(int, version.split(".")))


def parse_release(data, current=__version__):
    if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
        raise UpdateError("No stable release is available.")
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise UpdateError("Missing version tag.")
    version = tag[1:]
    if numbers(version) <= numbers(current):
        return None
    name = f"WhatsApp-Vault-Setup-{version}.exe"
    link = f"{RELEASES}/download/{tag}/{name}"
    assets = data.get("assets")
    matches = [a for a in assets if isinstance(a, dict) and a.get("name") == name] if isinstance(assets, list) else []
    if len(matches) != 1 or matches[0].get("browser_download_url") != link or matches[0].get("state") != "uploaded":
        raise UpdateError("The Windows installer is missing or still being published. Check again later.")
    size, digest = matches[0].get("size"), matches[0].get("digest")
    if (type(size) is not int or not 0 < size <= MAX_BYTES or not isinstance(digest, str)
            or not re.fullmatch("sha256:[a-f0-9]{64}", digest)):
        raise UpdateError("GitHub did not provide a valid installer size and SHA-256 digest.")
    return dict(version=version, url=link, size=size, sha256=digest[7:])


class _Redirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urlsplit(newurl)
        if (req.full_url == LATEST or dest.scheme != "https" or
                dest.netloc not in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}):
            raise UpdateError("Unexpected redirect. Update stopped.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url):
    req = Request(url, headers={"User-Agent": "WhatsAppVault-Updater", "Accept-Encoding": "identity"})
    return build_opener(_Redirects()).open(req, timeout=25)


def _latest():
    with _open(LATEST) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise UpdateError("Unexpected release metadata.")
    return parse_release(json.loads(raw))


def download(release, progress):
    with tempfile.NamedTemporaryFile(prefix="WhatsAppVault-", suffix=".exe", delete=False) as f:
        target = Path(f.name)
    try:
        digest = hashlib.sha256()
        total = 0
        with _open(release["url"]) as response, target.open("wb") as output:
            while block := response.read(256 * 1024):
                total += len(block)
                if total > release["size"]:
                    raise UpdateError("The installer exceeded its published size.")
                digest.update(block)
                output.write(block)
                progress(total)
        if total != release["size"] or digest.hexdigest() != release["sha256"]:
            raise UpdateError("The installer did not match GitHub’s SHA-256 digest. Download discarded.")
        return target
    except Exception:
        target.unlink(missing_ok=True)
        raise


class Updates:
    def __init__(self, db):
        self.db = db
        self.lock = threading.RLock()
        self.pid = None
        self.folder = None
        self.phase = "idle"
        self.release = None
        self.file = None
        self.received = 0
        self.error = ""
        self.checked = 0
        self.installing = False
        self.automatic = db.get_setting("check_app_updates", "0") == "1"

    def bind_desktop(self, pid):
        if sys.platform != "win32" or not pid or pid != os.getppid():
            return
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\WhatsAppVault") as key:
                folder = Path(winreg.QueryValueEx(key, "InstallDir")[0]).resolve()
            if (folder == Path(__file__).resolve().parents[1] and (folder / "Uninstall.exe").is_file()
                    and (folder / "python/pythonw.exe") == Path(sys.executable).resolve()):
                self.pid, self.folder = pid, folder
        except OSError:
            pass

    def status(self):
        with self.lock:
            release = self.release or {}
            return dict(current=__version__, latest=release.get("version"), size=release.get("size"),
                        received=self.received, phase=self.phase, error=self.error, checked=self.checked,
                        automatic=self.automatic, desktop=bool(self.pid), releases=RELEASES)

    def request(self, body):
        action = body.get("action")
        with self.lock:
            if action == "preference" and type(body.get("enabled")) is bool:
                self.db.set_setting("check_app_updates", "1" if body["enabled"] else "0")
                self.automatic = body["enabled"]
                return self.status()
            if action == "daily" and (not self.automatic or time.time() - self.checked < 86400):
                return self.status()
            if self.phase in ("downloading", "checking", "installing"):
                return self.status()
            if action in ("check", "daily"):
                # Keep a verified installer usable while refreshing the feed.
                self.phase = "checking"
                self.checked = time.time()
            elif action == "download" and self.phase == "available" and self.pid:
                if body.get("version") != self.release["version"]:
                    raise UpdateError("Check the available version again.")
                self.phase = "downloading"
            else:
                raise ValueError("Check for a new Windows release first.")
            self.error = ""
            threading.Thread(target=self._run, daemon=True, name="vault-updates").start()
            return self.status()

    def _run(self):
        try:
            if self.phase == "checking":
                release = _latest()
                with self.lock:
                    if self.file and self.release == release and self.file.is_file():
                        self.phase = "ready"
                    else:
                        self.cleanup()
                        self.release, self.received = release, 0
                        self.phase = "available" if release else "current"
            else:
                file = download(self.release, self._progress)
                with self.lock:
                    self.file, self.phase = file, "ready"
            return
        except UpdateError as exc:
            error = str(exc)
        except HTTPError as exc:
            error = {404: "No public release is available yet.", 403: "GitHub is limiting checks. Try later.",
                     429: "GitHub is limiting checks. Try later."}.get(exc.code, "GitHub couldn’t serve this update.")
        except Exception:
            error = "Couldn’t retrieve the update. Check your connection and free disk space, then retry."
        with self.lock:
            self.phase = "ready" if self.file else "error"
            self.error = error

    def _progress(self, count):
        with self.lock:
            self.received = count

    def install(self, version):
        with self.lock:
            if (not self.pid or not self.file or self.phase != "ready" or version != self.release["version"]
                    or numbers(version) <= numbers(__version__)):
                raise UpdateError("Download and verify the new version first.")
            try:
                digest = hashlib.sha256()
                with self.file.open("rb") as f:
                    while block := f.read(1024 * 1024):
                        digest.update(block)
                if digest.hexdigest() != self.release["sha256"]:
                    raise UpdateError("The downloaded file changed. Check for updates again.")
                # NSIS requires /D as the final unquoted argument, even for paths with spaces.
                command = f'"{self.file}" /WVUPDATE={self.pid} /D={self.folder}'
                subprocess.Popen(command, executable=str(self.file), cwd=self.folder)
            except OSError:
                raise UpdateError("Windows couldn’t start Setup. Check for updates again.") from None
            self.installing, self.phase = True, "installing"

    def cleanup(self):
        if self.file and not self.installing:
            self.file.unlink(missing_ok=True)
            self.file = None
