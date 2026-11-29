#!/usr/bin/env python3
"""Loopback-only static origin for echo-demo-app update artifacts (T-6019)."""

from __future__ import annotations

import argparse
import os
import signal
import stat
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Sequence


LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8457
DEFAULT_ROOT = Path("/var/lib/pantheon/echo-updates")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default=LOOPBACK)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--directory", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    return args


def validate_bind(bind: str) -> str:
    if bind != LOOPBACK:
        raise ValueError(f"refusing non-loopback bind {bind!r}; required {LOOPBACK}")
    return bind


def validate_publish_root(root: Path) -> Path:
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"publish root is not a directory: {root}")
    manifest = root / "latest.json"
    if not manifest.is_file():
        raise ValueError(f"publish manifest is missing or unreadable: {manifest}")
    readable_mode = manifest.stat().st_mode & (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    if not readable_mode or not os.access(manifest, os.R_OK):
        raise ValueError(f"publish manifest is missing or unreadable: {manifest}")
    if manifest.stat().st_size == 0:
        raise ValueError(f"publish manifest is empty: {manifest}")
    return root


class _StaticHandler(SimpleHTTPRequestHandler):
    """Read-only stdlib handler with journal-friendly request logs."""

    def log_message(self, format: str, *args: object) -> None:
        print(f"HTTP {self.address_string()} {format % args}", flush=True)


def make_server(bind: str, port: int, root: Path) -> ThreadingHTTPServer:
    validate_bind(bind)
    root = validate_publish_root(root)
    handler = partial(_StaticHandler, directory=str(root))
    server = ThreadingHTTPServer((bind, port), handler)
    server.daemon_threads = True
    return server


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        httpd = make_server(args.bind, args.port, args.directory)
    except (OSError, ValueError) as exc:
        print(f"echo-updates: {exc}", file=os.sys.stderr)
        return 1

    def stop(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    print(f"LISTEN {args.bind}:{httpd.server_port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
