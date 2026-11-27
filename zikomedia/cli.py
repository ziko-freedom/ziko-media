"""`ziko-media`: interactive management panel for operators (run with sudo).

    sudo ziko-media            numbered menus, no commands to remember
    sudo ziko-media status     the same information as one-shot commands (for scripts)

Standard library only. Settings that the master bot also edits (/files_setup) are written to the
same panel file, so the Telegram panel and this CLI always show the same values.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from zikomedia import __version__
from zikomedia.settings import DEFAULT_DATA_DIR, DEFAULT_ENV_FILE, parse_admin_ids, parse_env_file

SERVICE = "ziko-media"
APP_USER = "ziko-media"
APP_DIR = Path(os.environ.get("ZM_HOME", "/opt/ziko-media"))
BACKUP_DIR = Path("/var/backups/ziko-media")
TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
# Keys the CLI may write to the env file (the bot token is changed with its own action).
ENV_KEYS = ("ZM_BIND", "ZM_TRUSTED_PROXIES", "ZM_LOG_LEVEL", "ZM_MAX_BOTS_PER_USER", "ZM_ADMIN_IDS")


# ------------------------------------------------------------------ output helpers
def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if TTY else text


def green(t: str) -> str:
    return paint(t, "32")


def red(t: str) -> str:
    return paint(t, "31")


def yellow(t: str) -> str:
    return paint(t, "33")


def dim(t: str) -> str:
    return paint(t, "2")


def bold(t: str) -> str:
    return paint(t, "1")


def header(title: str) -> None:
    print()
    print(bold(paint(f"━━ {title} ", "36")) + paint("━" * max(0, 56 - len(title)), "36"))


def ok(flag: bool) -> str:
    return green("●") if flag else red("●")


def bar(percent: float, width: int = 22) -> str:
    percent = max(0.0, min(100.0, percent))
    filled = round(width * percent / 100)
    color = green if percent < 70 else yellow if percent < 90 else red
    return color("█" * filled) + dim("░" * (width - filled)) + f" {percent:5.1f}%"


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


# ------------------------------------------------------------------ env file
def env_path() -> Path:
    return Path(os.environ.get("ZM_ENV_FILE", str(DEFAULT_ENV_FILE)))


def read_env() -> dict[str, str]:
    try:
        return parse_env_file(env_path().read_text(encoding="utf-8"))
    except OSError:
        return {}


def data_dir(values: dict[str, str]) -> Path:
    return Path(values.get("ZM_DATA_DIR") or DEFAULT_DATA_DIR)


def set_env_values(path: Path, changes: dict[str, str | None]) -> None:
    """Rewrites KEY=VALUE lines (None removes a key); comments and other keys are kept."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip() if "=" in line else ""
        if key in changes and not line.lstrip().startswith("#"):
            seen.add(key)
            if changes[key] is not None:
                out.append(f"{key}={changes[key]}")
            continue
        out.append(line)
    out += [f"{k}={v}" for k, v in changes.items() if k not in seen and v is not None]
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        shutil.chown(tmp, "root", APP_USER)
    except (LookupError, PermissionError, OSError):
        pass
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


# ------------------------------------------------------------------ system helpers
def run(argv: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def service_state() -> str:
    try:
        return run(["systemctl", "is-active", SERVICE]).stdout.strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def service_pid() -> int:
    try:
        raw = run(["systemctl", "show", "-p", "MainPID", "--value", SERVICE]).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 0
    return int(raw) if raw.isdigit() else 0


def process_memory(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def cpu_percent(interval: float = 0.4) -> float:
    def sample() -> tuple[int, int]:
        fields = [int(x) for x in Path("/proc/stat").read_text().split("\n")[0].split()[1:]]
        return fields[3] + fields[4], sum(fields)
    try:
        idle1, total1 = sample()
        time.sleep(interval)
        idle2, total2 = sample()
    except OSError:
        return 0.0
    total = total2 - total1
    return 100.0 * (1 - (idle2 - idle1) / total) if total else 0.0


def memory() -> tuple[int, int]:
    info: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            info[key] = int(value.split()[0]) * 1024
    except OSError:
        return 0, 0
    return info.get("MemTotal", 0), info.get("MemTotal", 0) - info.get("MemAvailable", 0)


def tcp_ms(host: str, port: int, timeout: float = 4.0) -> float | None:
    start = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return None
    return (time.perf_counter() - start) * 1000


def https_check(url: str, timeout: float = 8.0) -> tuple[bool, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "ziko-media-cli"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context()) as resp:
            body = resp.read(100).decode(errors="replace")
            return resp.status == 200 and body.startswith("ziko-media"), f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except ssl.SSLError:
        return False, "invalid HTTPS certificate"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(getattr(exc, "reason", exc))[:80]


def docker_gateway() -> str | None:
    """Gateway of a Docker network that has a Caddy container (reverse proxy on this host)."""
    if shutil.which("docker") is None:
        return None
    try:
        names = run(["docker", "ps", "--format", "{{.Names}}"]).stdout.split()
        caddy = next((n for n in names if "caddy" in n.lower()), None)
        if caddy is None:
            return None
        nets = json.loads(run(["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", caddy]).stdout)
        for net in nets:
            info = json.loads(run(["docker", "network", "inspect", net, "-f", "{{json .IPAM.Config}}"]).stdout)
            for cfg in info or []:
                if cfg.get("Gateway") and cfg.get("Subnet"):
                    return f"{cfg['Gateway']}|{cfg['Subnet']}|{caddy}"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return None


# ------------------------------------------------------------------ panel values (shared with the bot)
def panel_values(values: dict[str, str]) -> dict[str, str]:
    from zikomedia import runtime_config
    return runtime_config.load(data_dir(values))


def save_panel(values: dict[str, str], changes: dict[str, str]) -> None:
    from zikomedia import runtime_config
    directory = data_dir(values)
    stored = runtime_config.load(directory)
    stored.update(changes)
    runtime_config.save(directory, stored)
    path = runtime_config.panel_path(directory)
    try:
        shutil.chown(path, APP_USER, APP_USER)
    except (LookupError, PermissionError, OSError):
        pass


def registry_rows(values: dict[str, str]) -> list[dict[str, object]]:
    import sqlite3
    path = data_dir(values) / "bots.sqlite3"
    if not path.is_file():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        rows = conn.execute("SELECT bot_id, user_id, username, enabled, created_at FROM bots ORDER BY created_at")
        return [dict(zip(("bot_id", "user_id", "username", "enabled", "created_at"), r, strict=True)) for r in rows]
    finally:
        conn.close()


def set_bot_enabled(values: dict[str, str], bot_id: int, enabled: bool) -> bool:
    import sqlite3
    conn = sqlite3.connect(data_dir(values) / "bots.sqlite3", timeout=10)
    try:
        changed = conn.execute("UPDATE bots SET enabled = ? WHERE bot_id = ?", (int(enabled), bot_id)).rowcount
        conn.commit()
        return changed == 1
    finally:
        conn.close()


# ------------------------------------------------------------------ screens
def show_overview(values: dict[str, str]) -> None:
    from zikomedia.status import collect
    state = service_state()
    header(f"ZIKO Media {__version__}")
    print(f"  {ok(state == 'active')} service      {state}")
    pid = service_pid()
    if pid:
        print(f"  {dim('·')} process      pid {pid}, memory {human(process_memory(pid))}")
    report = collect(values, data_dir(values))
    print(f"  {ok(bool(report.get('enabled')))} files        {'on' if report.get('enabled') else 'off'}"
          f"  {dim(str(report.get('public_url', '')))}")
    if report.get("schema") is not None:
        print(f"  {dim('·')} usage        {report.get('files', 0)} files, {human(int(report.get('stored_bytes', 0)))}, "
              f"{report.get('downloads', 0)} downloads, {report.get('active_links', 0)} active links")
    print(f"  {dim('·')} child bots   {len(registry_rows(values))}")
    if report.get("error"):
        print(f"  {red('!')} {report['error']}")
    header("Server")
    total, used = memory()
    disk = shutil.disk_usage(data_dir(values) if data_dir(values).exists() else "/")
    print(f"  CPU    {bar(cpu_percent())}   {os.cpu_count()} cores, load {os.getloadavg()[0]:.2f}")
    if total:
        print(f"  RAM    {bar(100 * used / total)}   {human(used)} / {human(total)}")
    print(f"  Disk   {bar(100 * disk.used / disk.total)}   {human(disk.free)} free")


def show_connectivity(values: dict[str, str]) -> None:
    header("Connectivity")
    for label, host, port in (("Internet (1.1.1.1)", "1.1.1.1", 53), ("Telegram API", "api.telegram.org", 443)):
        ms = tcp_ms(host, port)
        print(f"  {ok(ms is not None)} {label:<20} {f'{ms:.0f} ms' if ms is not None else 'unreachable'}")
    url = (panel_values(values).get("ZM_PUBLIC_URL") or values.get("ZM_PUBLIC_URL") or "").rstrip("/")
    if url:
        good, detail = https_check(f"{url}/healthz")
        print(f"  {ok(good)} {'Public address':<20} {url}  {dim(detail)}")
        if not good:
            print(dim("      DNS, ports 80/443, HTTPS certificate or the reverse proxy is not ready yet."))
    else:
        print(f"  {yellow('●')} {'Public address':<20} not set (Files settings)")


# ------------------------------------------------------------------ interactive menu
class Menu:
    def __init__(self, inp: Callable[[str], str] = input) -> None:
        self.inp = inp

    def ask(self, prompt: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        try:
            value = self.inp(f"  {prompt}{suffix}: ").strip()
        except EOFError:
            return default
        return value or default

    def confirm(self, prompt: str) -> bool:
        return self.ask(f"{prompt} (y/N)").lower() in {"y", "yes"}

    def choose(self, title: str, items: Sequence[str]) -> int | None:
        header(title)
        for i, item in enumerate(items, 1):
            print(f"  {bold(str(i)):>3}) {item}")
        print(f"  {bold('0'):>3}) back")
        raw = self.ask("choose")
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return int(raw) - 1
        return None

    def pause(self) -> None:
        self.ask(dim("Enter to continue"))


def files_menu(menu: Menu) -> None:
    while True:
        values = read_env()
        current = {**{k: v for k, v in values.items() if k.startswith("ZM_")}, **panel_values(values)}
        enabled = current.get("ZM_ENABLED", "0") == "1"
        items = [
            f"{'Turn OFF' if enabled else 'Turn ON'} the files service",
            f"Public domain          {current.get('ZM_PUBLIC_URL', '-')}",
            f"Max file size          {current.get('ZM_MAX_MB', '20')} MB",
            f"Default expiry         {current.get('ZM_DEFAULT_EXPIRY_DAYS', '30')} days (0 = never)",
            f"Quota per bot          {current.get('ZM_TENANT_QUOTA_MB', '2048')} MB",
        ]
        choice = menu.choose("Files settings (same values as /files_setup in the bot)", items)
        if choice is None:
            return
        change: dict[str, str] = {}
        if choice == 0:
            if not enabled and not current.get("ZM_PUBLIC_URL"):
                print(yellow("  Set the public domain first."))
                continue
            change["ZM_ENABLED"] = "0" if enabled else "1"
        elif choice == 1:
            from zikomedia.setup_panel import normalize_url
            url, reason = normalize_url(menu.ask("domain, e.g. files.example.com"))
            if url is None:
                print(red(f"  {reason}".replace("<code>", "").replace("</code>", "")))
                continue
            change["ZM_PUBLIC_URL"] = url
        else:
            key, low, high = {2: ("ZM_MAX_MB", 1, 20), 3: ("ZM_DEFAULT_EXPIRY_DAYS", 0, 3650),
                              4: ("ZM_TENANT_QUOTA_MB", 1, 10_000_000)}[choice]
            raw = menu.ask(f"new value ({low}-{high})")
            if not raw.isdigit() or not low <= int(raw) <= high:
                print(red("  invalid value"))
                continue
            change[key] = raw
        save_panel(values, change)
        restart_service()
        print(green("  saved and applied"))


def bots_menu(menu: Menu) -> None:
    while True:
        values = read_env()
        rows = registry_rows(values)
        if not rows:
            header("Child bots")
            print("  No child bots yet. Users connect them in the master bot (➕ اتصال ربات جدید).")
            menu.pause()
            return
        items = [f"@{r['username']:<28} owner {r['user_id']:<12} "
                 f"{green('running') if r['enabled'] else red('stopped')}" for r in rows]
        choice = menu.choose("Child bots (choose one to start/stop)", items)
        if choice is None:
            return
        row = rows[choice]
        enable = not bool(row["enabled"])
        if menu.confirm(f"{'Start' if enable else 'Stop'} @{row['username']}?"):
            set_bot_enabled(values, int(row["bot_id"]), enable)
            restart_service()
            print(green("  done"))


def server_menu(menu: Menu) -> None:
    while True:
        values = read_env()
        items = [
            f"Admins (master bot)          {values.get('ZM_ADMIN_IDS', '-')}",
            f"Bots per user                {values.get('ZM_MAX_BOTS_PER_USER', '1')}",
            f"Log level                    {values.get('ZM_LOG_LEVEL', 'INFO')}",
            f"Listen address               {values.get('ZM_BIND', '127.0.0.1:8095')}",
            "Connect to a Caddy container on this server (auto-detect)",
            "Replace the master bot token",
        ]
        choice = menu.choose("Server settings", items)
        if choice is None:
            return
        change: dict[str, str | None] = {}
        if choice == 0:
            raw = menu.ask("numeric Telegram IDs, comma separated", values.get("ZM_ADMIN_IDS", ""))
            try:
                change["ZM_ADMIN_IDS"] = ",".join(str(i) for i in sorted(parse_admin_ids(raw)))
            except ValueError as exc:
                print(red(f"  {exc}"))
                continue
        elif choice == 1:
            raw = menu.ask("0-100")
            if not raw.isdigit() or int(raw) > 100:
                print(red("  invalid value"))
                continue
            change["ZM_MAX_BOTS_PER_USER"] = raw
        elif choice == 2:
            raw = menu.ask("DEBUG / INFO / WARNING / ERROR", values.get("ZM_LOG_LEVEL", "INFO")).upper()
            if raw not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
                print(red("  invalid value"))
                continue
            change["ZM_LOG_LEVEL"] = raw
        elif choice == 3:
            raw = menu.ask("host:port", values.get("ZM_BIND", "127.0.0.1:8095"))
            host, _, port = raw.rpartition(":")
            if not host or not port.isdigit():
                print(red("  invalid address"))
                continue
            change["ZM_BIND"] = raw
        elif choice == 4:
            found = docker_gateway()
            if found is None:
                print(yellow("  No running Caddy container found. Use 'Listen address' for a host proxy."))
                continue
            gateway, subnet, caddy = found.split("|")
            print(f"  Caddy container {bold(caddy)}: gateway {gateway}, network {subnet}")
            if not menu.confirm(f"Listen on {gateway}:8095 and trust {subnet}?"):
                continue
            change.update(ZM_BIND=f"{gateway}:8095", ZM_TRUSTED_PROXIES=subnet)
            print(dim(f"  In that Caddyfile:  <domain> {{ reverse_proxy {gateway}:8095 }}"))
        else:
            if not replace_token(menu):
                continue
            restart_service()
            continue
        set_env_values(env_path(), change)
        restart_service()
        print(green("  saved and applied"))


def replace_token(menu: Menu) -> bool:
    import getpass
    from zikomedia.settings import BOT_TOKEN_RE
    token = getpass.getpass("  new master bot token (hidden): ").strip()
    if not BOT_TOKEN_RE.fullmatch(token):
        print(red("  that is not a BotFather token"))
        return False
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/getMe")
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:
            me = json.loads(resp.read())
    except (urllib.error.URLError, OSError, ValueError):
        print(red("  Telegram rejected the token or is unreachable"))
        return False
    if not me.get("ok"):
        print(red("  Telegram rejected the token"))
        return False
    username = me["result"].get("username", "")
    if not menu.confirm(f"Use @{username} as the master bot?"):
        return False
    set_env_values(env_path(), {"ZM_BOT_TOKEN": token})
    print(green(f"  master bot is now @{username}"))
    return True


def restart_service() -> int:
    code = subprocess.call(["systemctl", "restart", SERVICE])
    time.sleep(2)
    if service_state() != "active":
        print(red("  the service did not start; see 'Logs'"))
    return code


def backup_now(values: dict[str, str]) -> Path | None:
    source = data_dir(values)
    if not source.is_dir():
        print(red(f"  {source} does not exist"))
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = BACKUP_DIR / f"ziko-media-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.tar.gz"
    import sqlite3
    staging = BACKUP_DIR / ".staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(mode=0o700)
    try:
        for db in source.glob("*.sqlite3"):  # consistent snapshots of live databases
            src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
            dst = sqlite3.connect(staging / db.name)
            src.backup(dst)
            dst.close()
            src.close()
        with tarfile.open(target, "w:gz") as tar:
            for item in sorted(source.iterdir()):
                if item.suffix == ".sqlite3" or item.name.endswith(("-wal", "-shm")):
                    continue
                tar.add(item, arcname=item.name)
            for snap in sorted(staging.iterdir()):
                tar.add(snap, arcname=snap.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    os.chmod(target, 0o600)
    return target


def interactive() -> int:
    menu = Menu()
    while True:
        values = read_env()
        show_overview(values)
        choice = menu.choose("ZIKO Media — management", [
            "Connectivity check (internet, Telegram, public domain)",
            "Files settings",
            "Child bots",
            "Server settings",
            "Live logs",
            "Restart the service",
            "Back up now",
            "Update to the latest version",
            "Uninstall",
        ])
        if choice is None:
            return 0
        if choice == 0:
            show_connectivity(values)
            menu.pause()
        elif choice == 1:
            files_menu(menu)
        elif choice == 2:
            bots_menu(menu)
        elif choice == 3:
            server_menu(menu)
        elif choice == 4:
            print(dim("  Ctrl+C to return"))
            try:
                subprocess.call(["journalctl", "-u", SERVICE, "-n", "100", "-f", "--no-pager"])
            except KeyboardInterrupt:
                pass
        elif choice == 5:
            restart_service()
            print(green("  restarted") if service_state() == "active" else "")
        elif choice == 6:
            target = backup_now(values)
            if target:
                print(green(f"  {target} ({human(target.stat().st_size)})"))
                print(dim("  It contains bot-tokens.key: keep it private and off this server."))
            menu.pause()
        elif choice == 7:
            if menu.confirm("Update now? Settings and files are kept"):
                return subprocess.call(["bash", str(APP_DIR / "install.sh"), "--update"])
        elif choice == 8:
            purge = menu.confirm("Also delete ALL files and settings (cannot be undone)?")
            if menu.confirm("Uninstall ZIKO Media now?"):
                return subprocess.call(["bash", str(APP_DIR / "scripts/uninstall.sh"), *(["--purge"] if purge else [])])


# ------------------------------------------------------------------ entry point
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ziko-media",
                                     description="ZIKO Media management. Without a command: interactive panel.")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    status = sub.add_parser("status", help="service, settings, storage and usage")
    status.add_argument("--json", action="store_true")
    sub.add_parser("check", help="connectivity: internet, Telegram, public domain")
    logs = sub.add_parser("logs", help="service logs (tokens are redacted)")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("-n", "--lines", type=int, default=200)
    sub.add_parser("restart", help="restart the service")
    sub.add_parser("backup", help="back up data to /var/backups/ziko-media")
    sub.add_parser("update", help="update to the latest code (keeps settings and data)")
    sub.add_parser("version", help="show the version")
    args = parser.parse_args(argv)

    if args.command == "version":
        print(f"ziko-media {__version__}")
        return 0
    if os.geteuid() != 0:
        print("Run with sudo: sudo ziko-media", file=sys.stderr)
        return 13
    values = read_env()
    if args.command is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            try:
                return interactive()
            except KeyboardInterrupt:
                print()
                return 0
        parser.print_help()
        return 0
    if args.command == "status":
        from zikomedia.status import cmd_status
        if not args.json:
            print(f"ZIKO Media {__version__} — service: {service_state()}")
        return cmd_status(values, data_dir(values), as_json=args.json)
    if args.command == "check":
        show_connectivity(values)
        return 0
    if args.command == "logs":
        cmd = ["journalctl", "-u", SERVICE, "-n", str(args.lines), "--no-pager"] + (["-f"] if args.follow else [])
        return subprocess.call(cmd)
    if args.command == "restart":
        return restart_service()
    if args.command == "backup":
        target = backup_now(values)
        if target:
            print(target)
        return 0 if target else 1
    if args.command == "update":
        return subprocess.call(["bash", str(APP_DIR / "install.sh"), "--update"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
