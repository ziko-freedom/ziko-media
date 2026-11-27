"""`ziko-media` command for operators (run with sudo)."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from zikomedia import __version__
from zikomedia.settings import DEFAULT_DATA_DIR, DEFAULT_ENV_FILE, read_env_file

SERVICE = "ziko-media"
APP_DIR = Path(os.environ.get("ZM_HOME", "/opt/ziko-media"))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ziko-media", description="ZIKO Media - file hosting for Telegram bots")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    status = sub.add_parser("status", help="service, settings, storage and usage")
    status.add_argument("--json", action="store_true")
    logs = sub.add_parser("logs", help="service logs (tokens are redacted)")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("-n", "--lines", type=int, default=200)
    sub.add_parser("restart", help="restart the service")
    sub.add_parser("update", help="update to the latest code (keeps settings and data)")
    sub.add_parser("version", help="show the version")
    args = parser.parse_args(argv)

    if args.command == "version":
        print(f"ziko-media {__version__}")
        return 0
    if args.command == "logs":
        cmd = ["journalctl", "-u", SERVICE, "-n", str(args.lines), "--no-pager"] + (["-f"] if args.follow else [])
        os.execvp(cmd[0], cmd)
    if args.command == "restart":
        return subprocess.call(["systemctl", "restart", SERVICE])
    if args.command == "update":
        os.execvp("bash", ["bash", str(APP_DIR / "install.sh"), "--update"])
    if args.command == "status":
        env_file = Path(os.environ.get("ZM_ENV_FILE", str(DEFAULT_ENV_FILE)))
        if os.geteuid() != 0 and not os.access(env_file, os.R_OK):
            print("Run with sudo: sudo ziko-media status", file=sys.stderr)
            return 13
        values = read_env_file(env_file)
        from zikomedia.status import cmd_status
        if not args.json:
            active = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True,
                                    check=False).stdout.strip() or "unknown"
            print(f"ZIKO Media {__version__} — service: {active}")
        return cmd_status(values, Path(values.get("ZM_DATA_DIR") or DEFAULT_DATA_DIR), as_json=args.json)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
