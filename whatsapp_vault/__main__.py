"""CLI entrypoint for WhatsApp Vault (`python -m whatsapp_vault`)."""

from __future__ import annotations

import argparse
import sys
import webbrowser
from pathlib import Path

from .config import VaultConfig, default_data_dir
from .server import VaultApp, VaultHTTPServer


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
    app.updates.bind_desktop(args.desktop_pid)
    srv = VaultHTTPServer(app, host="127.0.0.1", port=cfg.port)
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
        app.close()
    return 42 if app.updates.installing else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
