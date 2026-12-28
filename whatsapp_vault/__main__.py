"""CLI entrypoint for WhatsApp Vault (`python -m whatsapp_vault`)."""

from __future__ import annotations

import argparse
import os
import threading
import time
import sys
import webbrowser
from pathlib import Path

from .config import VaultConfig, default_data_dir
from .server import VaultApp, VaultHTTPServer


def _watch_desktop(server: VaultHTTPServer, pid: int | None) -> None:
    """Stop accepting work when our native parent exits unexpectedly."""
    if sys.platform != "win32" or not pid or pid != os.getppid():
        return
    import _winapi

    # Keep a handle, not a polling loop over a potentially recycled process ID.
    handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    def wait_for_exit():
        try:
            if _winapi.WaitForSingleObject(handle, _winapi.INFINITE) == _winapi.WAIT_OBJECT_0:
                server.app.usb_auto.stop.set()
                server.shutdown()
        finally:
            _winapi.CloseHandle(handle)
    threading.Thread(target=wait_for_exit, name="vault-desktop-lifetime", daemon=True).start()


def _finish_writes(app: VaultApp) -> None:
    """Let a started import or sync finish before closing its database."""
    app.usb_auto.stop.set()
    while True:
        with app.request_lock, app.usb_auto.lock:
            worker = app.enrich_manager.worker
            if not app.active_posts and not (worker and worker.is_alive()):
                try:
                    app.usb_manager._check_idle()
                except RuntimeError:
                    pass
                else:
                    return
        time.sleep(.2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="whatsapp-vault",
        description="WhatsApp Vault — Local WhatsApp backup app.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir(),
        help="Directory to store vault.db, deduplicated media, and local exports.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Localhost TCP port to bind (default: automatic free port).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically launch the browser.",
    )
    parser.add_argument(
        "--print-url-file",
        type=Path,
        default=None,
        help="Optional file path where the signed localhost launch URL is written once ready.",
    )
    parser.add_argument("--desktop-pid", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    cfg = VaultConfig(
        data_dir=args.data_dir,
        host="127.0.0.1",
        port=args.port,
        open_browser=not args.no_browser,
    )
    app = VaultApp(cfg)
    app.desktop_attached = bool(args.desktop_pid)
    app.updates.bind_desktop(args.desktop_pid)
    srv = VaultHTTPServer(app, host="127.0.0.1", port=cfg.port)
    _watch_desktop(srv, args.desktop_pid)
    url = srv.launch_url

    if args.print_url_file:
        args.print_url_file.parent.mkdir(parents=True, exist_ok=True)
        args.print_url_file.write_text(url, encoding="utf-8")

    print(f"WhatsApp Vault listening on {url}", flush=True)
    if cfg.open_browser:
        webbrowser.open(url)

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if args.desktop_pid:
            _finish_writes(app)
        app.close()
    return 42 if app.updates.installing else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
