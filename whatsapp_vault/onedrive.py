"""Direct uploads for the media portion of a paired OneDrive vault."""
import os
from pathlib import Path
import secrets
import subprocess
import time

from .cloud_sync import MARKER, _matches_sha, _media_path, validate_sync_folder


def remote_path(db):
    folder = validate_sync_folder(db, Path(db.get_setting("sync_folder")))
    if not db.get_setting("sync_v2_id"):
        raise ValueError("Pair a OneDrive folder first.")
    roots = [Path(value).resolve() for key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
             if (value := os.getenv(key)) and Path(value).is_absolute()]
    for root in sorted(roots, key=lambda p: len(p.parts), reverse=True):
        if folder != root and folder.is_relative_to(root):
            return "vault:" + folder.relative_to(root).as_posix()
    raise ValueError("Choose a dedicated folder inside a recognized OneDrive account.")


class Client:
    def __init__(self, db, setup=False):
        import win32crypt

        self.db = db
        self.exe = Path(__file__).resolve().parents[1] / "rclone.exe"
        root = db.db_path.parent
        self.config = root / "onedrive.conf"
        key = root / "onedrive.key"
        if key.resolve() != key or self.config.resolve() != self.config:
            raise ValueError("OneDrive settings cannot be links.")
        if setup and not key.exists():
            with key.open("xb") as stream:
                stream.write(win32crypt.CryptProtectData(secrets.token_hex(32).encode(), None, None, None, None, 1))
        password = win32crypt.CryptUnprotectData(key.read_bytes(), None, None, None, 1)[1].decode("ascii")
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("RCLONE_")}
        self.env["RCLONE_CONFIG_PASS"] = password
        if setup and not self.config.exists():
            self.call("config", "encryption", "set", creating=True)
        if not self.config.read_bytes().startswith(b"# Encrypted rclone configuration"):
            raise RuntimeError("OneDrive credentials require encrypted storage.")

    def call(self, *args, data=b"", creating=False):
        env = self.env.copy()
        if creating:
            env["VAULT_KEY"] = env.pop("RCLONE_CONFIG_PASS")
            args = (*args, "--password-command", "cmd.exe /d /c echo %VAULT_KEY%")
        command = [str(self.exe), "--config", str(self.config), "--ask-password=false",
                   "--retries", "2", "--contimeout", "20s", "--timeout", "2m", *args]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            start = time.monotonic()
            try:
                while True:
                    try:
                        out, err = proc.communicate(data, timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        data = None
                        if self.db.get_setting("upload_paused") == "1" or (args[0] == "config" and time.monotonic()-start > 300):
                            raise RuntimeError("OneDrive operation stopped. Resume in Storage.")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        if proc.returncode:
            # Never include OAuth output, upload URLs or file names in errors.
            if b"quota" in err.lower() or b"insufficientstorage" in err.lower():
                raise RuntimeError("OneDrive is full. Free cloud space and retry.")
            raise RuntimeError("OneDrive request failed. Check sign-in, folder sync, quota and network. Retry in Storage.")
        return out

    def verify(self, remote):
        marker = self.call("cat", remote + "/" + MARKER, "--count", "33")
        if marker != self.db.get_setting("sync_v2_id").encode("ascii"):
            raise ValueError("OneDrive folder ID differs. Check the account and wait for the Vault marker to sync.")


def connect(db):
    remote = remote_path(db)
    client = Client(db, setup=True)
    client.call("config", "create", "vault", "onedrive", "config_type", "onedrive",
                "access_scopes", "Files.ReadWrite offline_access", "--non-interactive=false")
    client.verify(remote)
    db.set_settings({"direct_id": db.get_setting("sync_v2_id"), "direct_review": "1"})


def check_running(db):
    if db.get_setting("upload_paused") == "1":
        raise RuntimeError("Media uploads paused. Resume in Storage.")


def upload(db, pending, progress):
    from itertools import groupby

    remote = remote_path(db)
    if db.get_setting("direct_id") != db.get_setting("sync_v2_id"):
        raise ValueError("OneDrive pairing changed. Sign in again.")
    review = db.get_setting("direct_review") == "1"
    rows = db.selected_originals() if review else pending
    if not rows:
        if review:
            db.set_setting("direct_review", "0")
        return set()
    client = Client(db)
    client.verify(remote)
    ready = set()
    root = db.media_store.root
    # Work one hash directory at a time. No staging files or recursive unfiltered copy.
    for prefix, group in groupby(sorted(rows, key=lambda r: r["sha256"]), lambda r: r["sha256"][:2]):
        batch = list(group)
        names = []
        if progress:
            progress("OneDrive · checking local originals", len(ready), len(rows))
        for row in batch:
            check_running(db)
            path = _media_path(root, row["sha256"], row["rel_path"])
            if not _matches_sha(path, row["sha256"]):
                raise ValueError("Local original failed verification. Direct upload stopped.")
            names.append(path.name)
        if progress:
            progress("OneDrive · uploading and verifying originals", len(ready), len(rows))
        source = str(root / prefix)
        target = remote + "/media/" + prefix
        data = ("\n".join(names) + "\n").encode("ascii")
        options = (source, target, "--files-from-raw", "-", "--checkers", "4")
        client.call("copy", *options, "--checksum", "--immutable", "--no-update-modtime",
                    "--transfers", "3", data=data)
        matched = client.call("check", *options, "--one-way", "--match", "-", data=data)
        if set(matched.decode("utf8").splitlines()) != set(names):
            raise RuntimeError("OneDrive verification incomplete. Retry to check remaining originals.")
        ready.update(row["sha256"] for row in batch)
        if progress:
            progress("OneDrive · originals verified", len(ready), len(rows))
    check_running(db)
    client.verify(remote)
    if review:
        db.set_setting("direct_review", "0")
    return ready
