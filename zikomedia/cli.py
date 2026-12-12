"""`ziko-media`: interactive management panel for operators (run with sudo).

    sudo ziko-media            numbered menus, no commands to remember
    sudo ziko-media status     the same information as one-shot commands (for scripts)

Standard library only. Settings that the master bot also edits (/files_setup) are written to the
same panel file, so the Telegram panel and this CLI always show the same values.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import ssl
import stat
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
from zikomedia.backup_crypto import BackupCryptoError, decrypt_file, encrypt_file, generate_keypair
from zikomedia.numbers import is_uint, parse_uint
from zikomedia.settings import DEFAULT_DATA_DIR, DEFAULT_ENV_FILE, parse_admin_ids, parse_env_file

SERVICE = "ziko-media"
APP_USER = "ziko-media"
APP_DIR = Path(os.environ.get("ZM_HOME", "/opt/ziko-media"))
BACKUP_DIR = Path("/var/backups/ziko-media")
# Public key only: can encrypt an export copy but never decrypt it (see backup_crypto.py).
BACKUP_PUBLIC_KEY = BACKUP_DIR / "backup-public-key.pem"
TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
# Keys the CLI may write to the env file (the bot token is changed with its own action).
ENV_KEYS = ("ZM_BIND", "ZM_TRUSTED_PROXIES", "ZM_LOG_LEVEL", "ZM_MAX_BOTS_PER_USER", "ZM_ADMIN_IDS")


# ------------------------------------------------------------------ output helpers
# Terminal output is ASCII/box-drawing only: no Persian text and no emoji, because right-to-left
# text and wide glyphs break the layout of most SSH terminals.
_ANSI = re.compile(r"\033\[[0-9;]*m")


def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if TTY else text


def green(t: str) -> str:
    return paint(t, "32")


def red(t: str) -> str:
    return paint(t, "31")


def yellow(t: str) -> str:
    return paint(t, "33")


def cyan(t: str) -> str:
    return paint(t, "36")


def dim(t: str) -> str:
    return paint(t, "2")


def bold(t: str) -> str:
    return paint(t, "1")


def visible(text: str) -> int:
    return len(_ANSI.sub("", text))


def width() -> int:
    return max(72, min(110, shutil.get_terminal_size((96, 30)).columns))


def clear() -> None:
    if TTY:
        print("\033[H\033[2J", end="")


def header(title: str) -> None:
    print()
    print(bold(cyan(f"-- {title} ")) + cyan("-" * max(0, width() - len(title) - 4)))


def box(title: str, lines: Sequence[str]) -> None:
    inner = width() - 4
    print(cyan("+- ") + bold(title) + cyan(" " + "-" * max(0, inner - len(title) - 1) + "+"))
    for line in lines:
        pad = max(0, inner - visible(line))
        print(cyan("| ") + line + " " * pad + cyan(" |"))
    print(cyan("+" + "-" * (inner + 2) + "+"))


def _center(text: str, cell_width: int) -> str:
    """Centers ``text`` (which may carry ANSI color codes) within ``cell_width`` visible columns."""
    text = text[: cell_width + (len(text) - visible(text))]  # trim by visible length, not raw len
    extra = max(0, cell_width - visible(text))
    left = extra // 2
    return " " * left + text + " " * (extra - left)


def cards_row(cells: Sequence[tuple[str, str, str]]) -> None:
    """A fixed-width row of boxed stat cards: title, big value, small caption, each centered."""
    n = len(cells)
    inner = width() - 4
    cw = (inner - (n - 1)) // n
    top = cyan("+" + "+".join(["-" * cw] * n) + "+")
    print(top)
    print(cyan("|") + cyan("|").join(_center(t[0], cw) for t in cells) + cyan("|"))
    print(cyan("|") + cyan("|").join(_center(bold(t[1]), cw) for t in cells) + cyan("|"))
    print(cyan("|") + cyan("|").join(_center(dim(t[2]), cw) for t in cells) + cyan("|"))
    print(top)


def top_bar(state: str) -> None:
    host = socket.gethostname()
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    left = f" ZIKO MEDIA  v{__version__} "
    right = f" {host}  |  service: {state}  |  {now} "
    gap = max(1, width() - len(left) - len(right))
    line = left + " " * gap + right
    print(paint(line, "1;97;44") if TTY else line)


def ok(flag: bool) -> str:
    return green("[ OK ]") if flag else red("[FAIL]")


def note(text: str) -> None:
    print("  " + cyan("[INFO]") + " " + text)


def done(text: str) -> None:
    print("  " + green("[ OK ]") + " " + text)


def fail(text: str) -> None:
    print("  " + red("[FAIL]") + " " + text)


def warn(text: str) -> None:
    print("  " + yellow("[WARN]") + " " + text)


def bar(percent: float, width_: int = 24) -> str:
    percent = max(0.0, min(100.0, percent))
    filled = round(width_ * percent / 100)
    color = green if percent < 70 else yellow if percent < 90 else red
    return color("#" * filled) + dim("." * (width_ - filled)) + f" {percent:5.1f}%"


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def normalize_domain(text: str) -> tuple[str | None, str]:
    """(https base URL, "") or (None, English reason). Mirrors the bot's validation."""
    from urllib.parse import urlsplit
    value = text.strip().rstrip("/")
    if not value:
        return None, "empty value"
    if "://" not in value:
        value = "https://" + value
    parts = urlsplit(value)
    if parts.scheme != "https":
        return None, "the address must use https"
    host = (parts.hostname or "").lower()
    if not host or "." not in host or host == "localhost" or is_uint(host.replace(".", "")):
        return None, "enter a domain such as files.example.com (no IP address, no localhost)"
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password:
        return None, "enter only the domain, without a path or parameters"
    port = f":{parts.port}" if parts.port and parts.port != 443 else ""
    return f"https://{host}{port}", ""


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
    return parse_uint(raw, 0)


def master_bot_username() -> str:
    """The master bot's @username, read from its own startup log line (main.py logs it once at
    boot) -- no network call and no reading of the (secret) bot token needed."""
    try:
        out = run(["journalctl", "-u", SERVICE, "-n", "1000", "--no-pager", "-o", "cat"]).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    username = ""
    for line in out.splitlines():
        if "starting as @" in line:
            username = line.rsplit("@", 1)[-1].strip()
    return username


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
    """Operator-level enable/disable (run offline, outside the running service).

    Equal to the platform-admin web action: disabling here also locks the bot against the
    owner's own "run" button in the master bot, since a server operator's decision should not
    be one Telegram tap away from being undone.
    """
    import sqlite3
    conn = sqlite3.connect(data_dir(values) / "bots.sqlite3", timeout=10)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(bots)")}
        if "locked_by_admin" not in columns:
            conn.execute("ALTER TABLE bots ADD COLUMN locked_by_admin INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (locked_by_admin IN (0, 1))")
        changed = conn.execute(
            "UPDATE bots SET enabled = ?, locked_by_admin = ? WHERE bot_id = ?",
            (int(enabled), 0 if enabled else 1, bot_id)).rowcount
        conn.commit()
        return changed == 1
    finally:
        conn.close()


# ------------------------------------------------------------------ screens
def server_lines(values: dict[str, str]) -> list[str]:
    total, used = memory()
    target = data_dir(values) if data_dir(values).exists() else Path("/")
    disk = shutil.disk_usage(target)
    lines = [f"CPU    {bar(cpu_percent())}   {os.cpu_count()} cores, load {os.getloadavg()[0]:.2f}"]
    if total:
        lines.append(f"RAM    {bar(100 * used / total)}   {human(used)} / {human(total)}")
    lines.append(f"Disk   {bar(100 * disk.used / disk.total)}   {human(disk.free)} free")
    return lines


def connectivity_lines(values: dict[str, str]) -> list[str]:
    lines = []
    for label, host, port in (("Internet (1.1.1.1:53)", "1.1.1.1", 53),
                              ("Telegram API (443)", "api.telegram.org", 443)):
        ms = tcp_ms(host, port)
        lines.append(f"{ok(ms is not None)} {label:<24} {f'{ms:.0f} ms' if ms is not None else 'unreachable'}")
    url = (panel_values(values).get("ZM_PUBLIC_URL") or values.get("ZM_PUBLIC_URL") or "").rstrip("/")
    if url:
        good, detail = https_check(f"{url}/healthz")
        lines.append(f"{ok(good)} {'Public address':<24} {url}  {dim(detail)}")
        if not good:
            lines.append(dim("       DNS, ports 80/443, the HTTPS certificate or the reverse proxy is not ready."))
    else:
        lines.append(f"{yellow('[WARN]')} {'Public address':<24} not set (Files settings > Public domain)")
    return lines


def overview_cards(values: dict[str, str]) -> list[tuple[str, str, str]]:
    state = service_state()
    pid = service_pid()
    report = collect_report(values)
    bots = registry_rows(values)
    running = sum(1 for b in bots if b["enabled"])
    username = master_bot_username()
    if not report.get("enabled"):
        storage_caption = "files service off"
    elif not report.get("tenant_quota_mb"):
        storage_caption = "quota: unlimited"
    else:
        storage_caption = f"quota {report['tenant_quota_mb']} MB"
    return [
        ("SERVICE", state.upper(), f"pid {pid} / {human(process_memory(pid))}" if pid else "not running"),
        ("MASTER BOT", f"@{username}" if username else "unknown",
         "polling" if state == "active" else "stopped"),
        ("CHILD BOTS", f"{running} / {len(bots)}", f"{running} running" if bots else "none connected"),
        ("STORAGE", human(int(report.get("stored_bytes", 0))), storage_caption),
    ]


def collect_report(values: dict[str, str]) -> dict[str, object]:
    from zikomedia.status import collect
    return collect(values, data_dir(values))


def bots_table_lines(values: dict[str, str], *, limit: int = 8) -> list[str]:
    bots = registry_rows(values)
    if not bots:
        return [dim("  (no child bots connected yet -- send /connect_bot to the master bot)")]
    from zikomedia.status import per_tenant_usage
    usage = per_tenant_usage(data_dir(values) / "files.sqlite3")
    header = f"{'BOT':<22}{'OWNER':<14}{'STATUS':<12}{'FILES':>8}  {'STORAGE':>10}  {'DOWNLOADS':>10}"
    lines = [bold(header)]
    for b in bots[:limit]:
        u = usage.get(int(b["bot_id"]), {"files": 0, "stored": 0, "downloads": 0})
        status = green("enabled ") if b["enabled"] else red("disabled")
        lines.append(f"@{str(b['username']):<21}{str(b['user_id']):<14}{status:<12}"
                     f"{u['files']:>8}  {human(u['stored']):>10}  {u['downloads']:>10}")
    if len(bots) > limit:
        lines.append(dim(f"  ... and {len(bots) - limit} more (see: Child bots)"))
    return lines


def show_overview(values: dict[str, str]) -> None:
    cards_row(overview_cards(values))
    print()
    box("Resources", server_lines(values))
    box(f"Child bots ({len(registry_rows(values))})", bots_table_lines(values))
    report = collect_report(values)
    if not report.get("enabled"):
        warn("Files service is off -- run /files_setup in the master bot, or Files settings here, to turn it on.")
    if report.get("error"):
        fail(str(report["error"]))


def show_connectivity(values: dict[str, str]) -> None:
    box("Connectivity", connectivity_lines(values))


# ------------------------------------------------------------------ interactive menu
class Menu:
    def __init__(self, inp: Callable[[str], str] = input) -> None:
        self.inp = inp

    def ask(self, prompt: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        try:
            value = self.inp(f"  {bold('>')} {prompt}{suffix}: ").strip()
        except EOFError:
            return default
        return value or default

    def confirm(self, prompt: str) -> bool:
        return self.ask(f"{prompt} (y/N)").lower() in {"y", "yes"}

    def choose(self, title: str, items: Sequence[str]) -> int | None:
        lines = [f"{bold(f'{i:>2}')}  {item}" for i, item in enumerate(items, 1)]
        lines.append(dim(" 0  back"))
        box(title, lines)
        raw = self.ask("select")
        if is_uint(raw) and 1 <= int(raw) <= len(items):
            return int(raw) - 1
        return None

    def pause(self) -> None:
        self.ask(dim("press Enter to continue"))


def page(title: str) -> None:
    clear()
    top_bar(service_state())
    print()
    print("  " + bold(title))
    print()


def live_dashboard(values: dict[str, str]) -> None:
    try:
        while True:
            page("Live dashboard  (refresh 2s, Ctrl+C to return)")
            show_overview(values)
            time.sleep(1.6)
    except KeyboardInterrupt:
        print()


def files_menu(menu: Menu) -> None:
    while True:
        values = read_env()
        current = {**{k: v for k, v in values.items() if k.startswith("ZM_")}, **panel_values(values)}
        enabled = current.get("ZM_ENABLED", "0") == "1"
        page("Files settings  (shared with /files_setup in the master bot)")
        web_mb = current.get("ZM_MAX_MB", "20")
        web_limit_text = "Telegram only (no web links)" if web_mb == "0" else f"{web_mb} MB (larger files: Telegram only)"
        items = [
            f"{'Turn OFF' if enabled else 'Turn ON'} the files service      "
            f"{green('on') if enabled else red('off')}",
            f"Public domain            {current.get('ZM_PUBLIC_URL', dim('not set'))}",
            f"Web link size limit      {web_limit_text}",
            f"Default expiry           {current.get('ZM_DEFAULT_EXPIRY_DAYS', '30')} days (0 = never)",
            f"Storage quota per bot    {current.get('ZM_TENANT_QUOTA_MB', '2048')} MB (0 = unlimited)",
        ]
        choice = menu.choose("Files", items)
        if choice is None:
            return
        change: dict[str, str] = {}
        if choice == 0:
            if not enabled and not current.get("ZM_PUBLIC_URL"):
                warn("set the public domain first")
                menu.pause()
                continue
            change["ZM_ENABLED"] = "0" if enabled else "1"
        elif choice == 1:
            url, reason = normalize_domain(menu.ask("domain, for example files.example.com"))
            if url is None:
                fail(reason)
                menu.pause()
                continue
            change["ZM_PUBLIC_URL"] = url
        else:
            web_cap = 2000 if values.get("ZM_BOT_API_URL") else 20
            key, low, high = {2: ("ZM_MAX_MB", 0, web_cap), 3: ("ZM_DEFAULT_EXPIRY_DAYS", 0, 3650),
                              4: ("ZM_TENANT_QUOTA_MB", 0, 10_000_000)}[choice]
            prompt = f"new value ({low}-{high}, 0 = Telegram only)" if key == "ZM_MAX_MB" else f"new value ({low}-{high})"
            raw = menu.ask(prompt)
            if not is_uint(raw) or not low <= int(raw) <= high:
                fail("invalid value")
                menu.pause()
                continue
            change[key] = raw
        save_panel(values, change)
        restart_service()
        done("saved and applied")
        menu.pause()


def bots_menu(menu: Menu) -> None:
    while True:
        values = read_env()
        rows = registry_rows(values)
        page("Child bots")
        if not rows:
            box("Child bots", ["No child bots yet.",
                               dim("Users connect their bots in the master bot (button: connect a new bot).")])
            menu.pause()
            return
        items = [f"@{str(r['username']):<30} owner {str(r['user_id']):<14} "
                 f"{green('enabled ') if r['enabled'] else red('disabled')}" for r in rows]
        choice = menu.choose(f"Child bots ({len(rows)})  -  select one to enable/disable", items)
        if choice is None:
            return
        row = rows[choice]
        enable = not bool(row["enabled"])
        if menu.confirm(f"{'Enable' if enable else 'Disable'} @{row['username']}?"):
            set_bot_enabled(values, int(row["bot_id"]), enable)
            restart_service()
            done(f"@{row['username']} {'enabled' if enable else 'disabled'}")
            menu.pause()


def server_menu(menu: Menu) -> None:
    while True:
        values = read_env()
        page("Server settings")
        items = [
            f"Platform admins (Telegram IDs)   {values.get('ZM_ADMIN_IDS', '-')}",
            f"Child bots per user              {values.get('ZM_MAX_BOTS_PER_USER', '1')}",
            f"Log level                        {values.get('ZM_LOG_LEVEL', 'INFO')}",
            f"Listen address                   {values.get('ZM_BIND', '127.0.0.1:8095')}",
            f"Trusted proxy networks           {values.get('ZM_TRUSTED_PROXIES', '127.0.0.1/32')}",
            "Connect to a Caddy container on this server (auto-detect)",
            "Replace the master bot token",
            f"Local Bot API server (web links up to 2000 MB)   "
            f"{green('on') if values.get('ZM_BOT_API_URL') else dim('off')}",
        ]
        choice = menu.choose("Server", items)
        if choice is None:
            return
        change: dict[str, str | None] = {}
        if choice == 0:
            raw = menu.ask("numeric Telegram IDs, comma separated", values.get("ZM_ADMIN_IDS", ""))
            try:
                change["ZM_ADMIN_IDS"] = ",".join(str(i) for i in sorted(parse_admin_ids(raw)))
            except ValueError:
                fail("enter numeric Telegram user IDs, for example 123456789")
                menu.pause()
                continue
        elif choice == 1:
            raw = menu.ask("0-100")
            if not is_uint(raw) or int(raw) > 100:
                fail("invalid value")
                menu.pause()
                continue
            change["ZM_MAX_BOTS_PER_USER"] = raw
        elif choice == 2:
            raw = menu.ask("DEBUG / INFO / WARNING / ERROR", values.get("ZM_LOG_LEVEL", "INFO")).upper()
            if raw not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
                fail("invalid value")
                menu.pause()
                continue
            change["ZM_LOG_LEVEL"] = raw
        elif choice == 3:
            raw = menu.ask("host:port", values.get("ZM_BIND", "127.0.0.1:8095"))
            host, _, port = raw.rpartition(":")
            if not host or not is_uint(port) or not 1 <= int(port) <= 65535:
                fail("invalid address")
                menu.pause()
                continue
            change["ZM_BIND"] = raw
        elif choice == 4:
            raw = menu.ask("networks, comma separated", values.get("ZM_TRUSTED_PROXIES", "127.0.0.1/32"))
            import ipaddress
            try:
                nets = [str(ipaddress.ip_network(p.strip(), strict=False)) for p in raw.split(",") if p.strip()]
            except ValueError:
                fail("invalid network")
                menu.pause()
                continue
            change["ZM_TRUSTED_PROXIES"] = ",".join(nets)
        elif choice == 5:
            found = docker_gateway()
            if found is None:
                warn("no running Caddy container found; set 'Listen address' for a proxy on the host")
                menu.pause()
                continue
            gateway, subnet, caddy = found.split("|")
            note(f"Caddy container {bold(caddy)}: gateway {gateway}, network {subnet}")
            if not menu.confirm(f"Listen on {gateway}:8095 and trust {subnet}?"):
                continue
            change.update(ZM_BIND=f"{gateway}:8095", ZM_TRUSTED_PROXIES=subnet)
            note(f"In that Caddyfile:  <your-domain> {{ reverse_proxy {gateway}:8095 }}")
        elif choice == 6:
            if replace_token(menu):
                restart_service()
            menu.pause()
            continue
        else:
            local_bot_api_menu(menu)
            continue
        set_env_values(env_path(), change)
        restart_service()
        done("saved and applied")
        menu.pause()


BOT_API_CONTAINER = "ziko-media-botapi"
BOT_API_IMAGE = "aiogram/telegram-bot-api:9.2"  # pinned: ":latest" can change under a running server
BOT_API_ENV = Path("/etc/ziko-media/bot-api.env")
BOT_API_PORT = 8081


def bot_api_running() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        out = run(["docker", "ps", "--filter", f"name=^{BOT_API_CONTAINER}$", "--format", "{{.Names}}"]).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return BOT_API_CONTAINER in out.split()


def local_bot_api_menu(menu: Menu) -> None:
    """Runs Telegram's official Bot API server in Docker so web links work up to 2000 MB."""
    while True:
        values = read_env()
        enabled = bool(values.get("ZM_BOT_API_URL"))
        page("Local Bot API server  (web links up to 2000 MB)")
        box("Status", [
            f"{ok(enabled)} Configured     {values.get('ZM_BOT_API_URL', 'no (Telegram cloud, web limit 20 MB)')}",
            f"{ok(bot_api_running())} Container      {BOT_API_CONTAINER}",
            dim("Large files are delivered inside Telegram either way; this only raises the web limit."),
        ])
        choice = menu.choose("Local Bot API", ["Disable and return to the Telegram cloud" if enabled
                                                else "Enable (needs Docker and an api_id from my.telegram.org)"])
        if choice is None:
            return
        if enabled:
            disable_bot_api(menu, values)
        else:
            enable_bot_api(menu, values)
        menu.pause()


def enable_bot_api(menu: Menu, values: dict[str, str]) -> None:
    import getpass
    if shutil.which("docker") is None:
        fail("Docker is not installed on this server")
        return
    note("Create an application at https://my.telegram.org > API development tools.")
    api_id = menu.ask("api_id (numbers only)")
    if not is_uint(api_id):
        fail("api_id must be a number")
        return
    api_hash = getpass.getpass("  > api_hash (hidden): ").strip()
    if len(api_hash) != 32 or any(c not in "0123456789abcdef" for c in api_hash.lower()):
        fail("api_hash must be 32 hexadecimal characters")
        return
    warn("Every bot is logged out of the Telegram cloud once. Going back later needs ~10 minutes.")
    if not menu.confirm("Start the local Bot API server now?"):
        return
    files_dir = data_dir(values) / "bot-api"
    files_dir.mkdir(parents=True, exist_ok=True)
    # Owner only. The Docker container is started as host root below, which bypasses file
    # permissions outright, so it does not need group or world access to bind-mount into itself.
    os.chmod(files_dir, 0o700)
    BOT_API_ENV.write_text(f"TELEGRAM_API_ID={api_id}\nTELEGRAM_API_HASH={api_hash}\nTELEGRAM_LOCAL=1\n",
                           encoding="utf-8")
    os.chmod(BOT_API_ENV, 0o600)
    del api_hash
    subprocess.call(["docker", "rm", "-f", BOT_API_CONTAINER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    code = subprocess.call(["docker", "run", "-d", "--name", BOT_API_CONTAINER, "--restart", "unless-stopped",
                            "--env-file", str(BOT_API_ENV), "-v", f"{files_dir}:/var/lib/telegram-bot-api",
                            "-p", f"127.0.0.1:{BOT_API_PORT}:8081", BOT_API_IMAGE])
    if code != 0:
        fail("the container did not start")
        return
    for _ in range(30):
        if tcp_ms("127.0.0.1", BOT_API_PORT, timeout=1) is not None:
            break
        time.sleep(1)
    else:
        fail("the server does not answer on 127.0.0.1:8081; check: docker logs " + BOT_API_CONTAINER)
        return
    set_env_values(env_path(), {"ZM_BOT_API_URL": f"http://127.0.0.1:{BOT_API_PORT}",
                                "ZM_BOT_API_FILES": str(files_dir)})
    save_panel(values, {"ZM_MAX_MB": "2000"})
    restart_service()
    done("local Bot API enabled; web links now work up to 2000 MB")
    warn("Test with one large upload. If it fails, open Logs and send the error.")


def disable_bot_api(menu: Menu, values: dict[str, str]) -> None:
    if not menu.confirm("Return to the Telegram cloud? Bots reconnect after ~10 minutes"):
        return
    subprocess.call(["docker", "rm", "-f", BOT_API_CONTAINER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    set_env_values(env_path(), {"ZM_BOT_API_URL": None, "ZM_BOT_API_FILES": None})
    save_panel(values, {"ZM_MAX_MB": "20"})
    marker = data_dir(values) / "bot-api-logged-out.json"
    marker.unlink(missing_ok=True)
    restart_service()
    done("back on the Telegram cloud (web limit 20 MB); bots may need ~10 minutes to reconnect")


def replace_token(menu: Menu) -> bool:
    import getpass
    from zikomedia.settings import BOT_TOKEN_RE
    token = getpass.getpass("  > new master bot token (hidden): ").strip()
    if not BOT_TOKEN_RE.fullmatch(token):
        fail("that is not a BotFather token")
        return False
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/getMe")
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:
            me = json.loads(resp.read())
    except (urllib.error.URLError, OSError, ValueError):
        fail("Telegram rejected the token or is unreachable")
        return False
    if not me.get("ok"):
        fail("Telegram rejected the token")
        return False
    username = me["result"].get("username", "")
    if not menu.confirm(f"Use @{username} as the master bot?"):
        return False
    set_env_values(env_path(), {"ZM_BOT_TOKEN": token})
    done(f"master bot is now @{username}")
    return True


def restart_service(action: str = "restart") -> int:
    code = subprocess.call(["systemctl", action, SERVICE])
    time.sleep(2)
    state = service_state()
    if action != "stop" and state != "active":
        fail(f"the service is {state}; open 'Logs' to see why")
    return code


def service_menu(menu: Menu) -> None:
    page("Service")
    choice = menu.choose("Service control", ["Restart", "Stop", "Start", "Status details (systemctl)"])
    if choice is None:
        return
    if choice == 3:
        subprocess.call(["systemctl", "--no-pager", "status", SERVICE])
    else:
        action = ("restart", "stop", "start")[choice]
        if action == "stop" and not menu.confirm("Stop ZIKO Media? Bots and download links stop working"):
            return
        restart_service(action)
        done(f"service {action}: {service_state()}")
    menu.pause()


BACKUP_KEEP = 7  # verified daily archives kept (1.6.5-c: 7, was 14); see zikomedia/backups.py
PRE_UPDATE_KEEP = 3  # pre-update backups (Rollback) kept beyond the normal rotation


def backup_now(values: dict[str, str], *, scheduled: bool = False) -> Path | None:
    """Atomic, verified backup (zikomedia/backups.py). The oldest regular archives are rotated
    out only AFTER the new one verified -- a failed backup never costs a good one. A backup that
    fails verification is kept as failed-<name> for inspection and is never rotated or restored
    by default. Encrypted exports (*.enc) are never deleted automatically (1.6.5 decision)."""
    from zikomedia import backups
    try:
        with backups.lock(BACKUP_DIR):
            try:
                target = backups.create(data_dir(values), BACKUP_DIR, version=__version__)
            except backups.BackupError as exc:
                _publish(values, backups.write_state(BACKUP_DIR, state="failed", stage="create",
                                                     error=str(exc)[:300]))
                fail(f"backup failed: {exc}")
                return None
            try:
                report = backups.verify(target)
            except backups.BackupVerifyError as exc:
                bad = target.with_name(f"failed-{target.name}")
                os.replace(target, bad)
                with contextlib.suppress(FileNotFoundError):
                    os.replace(target.with_name(target.name + ".sha256"), bad.with_name(bad.name + ".sha256"))
                _publish(values, backups.write_state(BACKUP_DIR, state="failed", stage="verify",
                                                     archive=bad.name, error=str(exc)[:300]))
                fail(f"backup verification failed, kept as {bad.name}: {exc}")
                return None
            removed = backups.rotate(BACKUP_DIR, BACKUP_KEEP)
            _publish(values, backups.write_state(
                BACKUP_DIR, state="ok", archive=target.name, size=target.stat().st_size, verified=True,
                files=report["files"], rotated=len(removed), scheduled=scheduled))
            return target
    except backups.BackupLocked:
        if scheduled:
            _publish(values, backups.write_state(BACKUP_DIR, state="skipped_locked"))
        fail("another backup is already running; try again in a minute")
        return None


def _publish(values: dict[str, str], state: dict[str, object]) -> None:
    from zikomedia import backups
    backups.publish_status(data_dir(values), state)


def pre_update_backup(values: dict[str, str]) -> Path | None:
    """A backup kept OUTSIDE the normal 14-slot rotation, specifically so Rollback can always
    find the one made right before the last Update, even if 14 regular backups have since run."""
    target = backup_now(values)
    if target is None:
        return None
    pre_update = target.with_name(f"pre-update-{target.name}")
    try:
        os.link(target, pre_update)  # same bytes, no second copy on disk (same directory)
    except OSError:
        shutil.copy2(target, pre_update)
    sidecar = target.with_name(target.name + ".sha256")
    if sidecar.is_file():  # so `ziko-media backup verify` can check the whole-file checksum too
        from zikomedia import backups
        backups.write_sidecar(pre_update, sidecar.read_text(encoding="ascii").split()[0])
    # Kept outside the 14-slot rotation, but no longer forever (1.6.2): every update used to add
    # one more full copy of the data, until the disk filled up. The newest few are enough to
    # roll back the last update or two.
    for old in sorted(BACKUP_DIR.glob("pre-update-ziko-media-*.tar.gz"))[:-PRE_UPDATE_KEEP]:
        for path in (old, old.with_name(old.name + ".sha256")):
            with contextlib.suppress(OSError):
                path.unlink()
    return pre_update


def cmd_backup_verify(file: str | None, *, as_json: bool = False) -> int:
    """`ziko-media backup verify FILE`: read-only; exit 0 = verified, 1 = failed, 2 = usage."""
    from zikomedia import backups
    if not file:
        print("usage: ziko-media backup verify FILE", file=sys.stderr)
        return 2
    path = Path(file)
    if not path.is_absolute() and not path.exists():
        path = BACKUP_DIR / file  # allow just the archive name
    try:
        report = backups.verify(path)
    except backups.BackupVerifyError as exc:
        if as_json:
            print(json.dumps({"state": "failed", "archive": path.name, "error": str(exc)}))
        else:
            fail(f"{path.name}: {exc}")
        return 1
    if as_json:
        print(json.dumps(report, sort_keys=True))
    else:
        dbs = ", ".join(f"{k} v{v['user_version']}" for k, v in report["databases"].items())
        done(f"{report['archive']}: OK ({report['files']} files, {dbs}; whole-file sha256 {report['sidecar']})")
    return 0


def latest_pre_update_backup() -> Path | None:
    candidates = sorted(BACKUP_DIR.glob("pre-update-ziko-media-*.tar.gz"))
    return candidates[-1] if candidates else None


def ensure_backup_keypair(menu: "Menu") -> bytes | None:
    """The public key used for "Export encrypted backup", generating one on first use.

    The private key is shown on screen EXACTLY ONCE and never written to any file on this
    server: if it isn't copied off this screen now, it is gone, and every future export is
    encrypted to a key nobody can ever open. Returns None if the operator does not confirm
    having saved it (so the caller can abort cleanly instead of leaving a half-done export).

    The public key is written to disk ONLY after the operator confirms the private key was
    saved off-server. Writing it earlier would mean an unconfirmed run still leaves a public
    key on disk; a later run would then silently reuse it and never show the private key
    again (bug fixed in 1.6.1): this was exactly the key-loss path.
    """
    if BACKUP_PUBLIC_KEY.is_file():
        return BACKUP_PUBLIC_KEY.read_bytes()
    warn("no backup encryption key exists yet; one will be generated now")
    private_pem, public_pem = generate_keypair()
    print()
    box("SAVE THIS PRIVATE KEY NOW -- shown once, never stored on this server", [
        "Copy everything between the BEGIN/END lines below to a password manager or an",
        "offline file on YOUR OWN computer, not on this server. Without it, nobody -- not",
        "even you -- can ever decrypt an exported backup encrypted with this key.",
    ])
    print(private_pem.decode("ascii"))
    if not menu.confirm("I have copied the private key above to a safe place OFF this server"):
        fail("export cancelled; nothing was saved on this server. Run again: a NEW key pair "
            "will be generated and the private key shown once more -- the one just shown above "
            "is now gone for good.")
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = BACKUP_PUBLIC_KEY.with_name(f".{BACKUP_PUBLIC_KEY.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)  # not secret: encrypt-only
    with os.fdopen(fd, "wb") as stream:
        stream.write(public_pem)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, BACKUP_PUBLIC_KEY)
    return public_pem


def export_encrypted_backup(menu: "Menu", values: dict[str, str]) -> tuple[Path, Path] | None:
    """Makes a fresh plaintext backup (same as "Backup now", still needed locally for Rollback)
    and ALSO writes an encrypted copy of it meant to leave this server. The plaintext archive is
    not touched or deleted by this -- deleting it is a separate, deliberate choice the operator
    makes after confirming the encrypted copy is safely stored elsewhere.

    Returns (encrypted, plaintext) so the caller can tell the operator exactly which plaintext
    file -- still holding the same secrets the encrypted copy protects -- is sitting next to it."""
    target = backup_now(values)
    if target is None:
        return None
    public_pem = ensure_backup_keypair(menu)
    if public_pem is None:
        return None
    encrypted = target.with_name(f"{target.name}.enc")
    encrypt_file(target, encrypted, public_pem)
    return encrypted, target


def restore_backup(archive: Path, target_dir: Path) -> None:
    """Extracts a backup made by backup_now() into ``target_dir``.

    Pure extraction, nothing systemd- or root-specific: the interactive menu below wraps this
    with stop/start of the live service and a safety copy of whatever was already in target_dir,
    but this function itself only needs a readable archive and a writable directory, which is
    what makes it something a test can actually exercise end to end.
    """
    if not archive.is_file():
        raise FileNotFoundError(f"backup archive not found: {archive}")
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tarfile.open(archive, "r:gz") as tar:
        # Reject anything trying to escape target_dir (a path-traversal member in a tampered or
        # corrupted archive) before extracting a single byte.
        root = target_dir.resolve()
        for member in tar.getmembers():
            resolved = (target_dir / member.name).resolve()
            if not resolved.is_relative_to(root):
                raise StorageRestoreError(f"refusing to extract unsafe archive member: {member.name}")
        from zikomedia.backups import MANIFEST_NAME
        members = [m for m in tar.getmembers() if m.name != MANIFEST_NAME]  # metadata, not data
        tar.extractall(target_dir, members=members, filter="data")  # noqa: S202 - validated above


class StorageRestoreError(RuntimeError):
    pass


def restore_backup_over_live_data(values: dict[str, str], archive: Path) -> Path:
    """Restores ``archive`` into the live data directory, keeping a dated safety copy of
    whatever was there first (so a bad restore, or a wrong archive, is itself reversible).
    Does not stop or start the service -- the caller (the interactive menu) does that, since
    this module has no systemd dependency and stays testable without root.
    """
    target = data_dir(values)
    safety: Path | None = None
    if target.exists():
        safety = target.with_name(f"{target.name}.pre-restore-{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
        shutil.move(str(target), str(safety))
    try:
        restore_backup(archive, target)
        if safety is not None:
            # B-06 (1.6.5): the restored directory is created by root (the CLI runs as root), so
            # without this the service user could no longer open its own data directory.
            st = safety.stat()
            os.chmod(target, stat.S_IMODE(st.st_mode))
            with contextlib.suppress(PermissionError):
                os.chown(target, st.st_uid, st.st_gid)
    except BaseException:
        if safety is not None:
            shutil.rmtree(target, ignore_errors=True)
            shutil.move(str(safety), str(target))
        raise
    return safety if safety is not None else target


def restore_and_restart(values: dict[str, str], archive: Path) -> None:
    restart_service("stop")
    try:
        safety = restore_backup_over_live_data(values, archive)
    except (StorageRestoreError, OSError, FileNotFoundError, tarfile.TarError) as exc:
        fail(f"restore failed, nothing was changed: {exc}")
        restart_service("start")
        return
    restart_service("start")
    if service_state() == "active":
        done(f"restored {archive.name}; the previous data is kept at {safety}")
    else:
        fail(f"restored {archive.name}, but the service did not come back up; check Logs. "
            f"The previous data is kept at {safety} if you need to revert this restore.")


PRE_UPDATE_COMMIT = "pre-update-commit.txt"  # written into the data dir by install.sh --update


def rollback_code_and_data(values: dict[str, str], archive: Path) -> int:
    """Rollback = BOTH the data and the code from right before the last Update.

    Before 1.6.2 this restored only the data and restarted whatever code was installed: the
    newer code then simply migrated the restored database forward again, and "install.sh
    --rollback" (code only) left a database whose schema the older code refuses to open
    (store.py: "schema vN is newer than this release") -- finding F-03 of the 1.6.1 audit.

    Order matters: stop; restore the pre-update data (schema of the OLD code); put back the
    recorded pre-update commit, which the restored data dir does not contain (the backup is
    taken before install.sh records it); then let install.sh --rollback move the code back and
    start the service, so the newer code never runs against the restored data in between.
    """
    commit_file = data_dir(values) / PRE_UPDATE_COMMIT
    commit = commit_file.read_text().strip() if commit_file.is_file() else ""
    restart_service("stop")
    try:
        safety = restore_backup_over_live_data(values, archive)
    except (StorageRestoreError, OSError, FileNotFoundError, tarfile.TarError) as exc:
        fail(f"restore failed, nothing was changed: {exc}")
        restart_service("start")
        return 1
    done(f"data restored from {archive.name}; the previous data is kept at {safety}")
    if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        warn("no pre-update code version was recorded; only the data was restored")
        restart_service("start")
        return 0 if service_state() == "active" else 1
    restored_commit_file = data_dir(values) / PRE_UPDATE_COMMIT
    restored_commit_file.write_text(commit + "\n")
    code = subprocess.call(["bash", str(APP_DIR / "install.sh"), "--rollback"])
    if code != 0 and service_state() != "active":
        # install.sh stopped before starting anything (e.g. the recorded commit is not in the
        # checkout): never leave the platform down (finding B-03 of the 1.6.3 audit). The code
        # is unchanged (still the newer release) and runs on the restored data, so it migrates
        # it forward again; nothing is lost -- the data from before this rollback is at `safety`.
        restart_service("start")
        fail(f"the code rollback failed (exit {code}); the service was started again on the "
             f"current code with the restored data. The data from before this rollback is kept "
             f"at {safety}. Check the output above, then retry or restore that copy.")
    return code


def restore_menu(menu: Menu, values: dict[str, str]) -> None:
    page("Restore from backup")
    backups = sorted(BACKUP_DIR.glob("*ziko-media-*.tar.gz"), reverse=True)
    if not backups:
        fail(f"no backups found in {BACKUP_DIR}")
        menu.pause()
        return
    items = [f"{p.name}  ({human(p.stat().st_size)}, {datetime.fromtimestamp(p.stat().st_mtime, UTC):%Y-%m-%d %H:%M} UTC)"
            for p in backups[:20]]
    choice = menu.choose("Choose a backup to restore", items)
    if choice is None:
        return
    archive = backups[choice]
    warn("the service will be STOPPED during restore, and the current data will be kept as a "
        "dated copy next to it (nothing is deleted).")
    if menu.confirm(f"Restore {archive.name} now?"):
        restore_and_restart(values, archive)
    menu.pause()


MAIN_ITEMS = (
    "Live dashboard",
    "Connectivity check     internet, Telegram, public domain",
    "Files settings         on/off, domain, size, expiry, quota",
    "Child bots             list, enable, disable",
    "Server settings        admins, limits, listen address, Caddy, token",
    "Logs                   live service log",
    "Service                restart, stop, start",
    "Backup now             /var/backups/ziko-media",
    "Export encrypted backup   safe copy to take off this server",
    "Restore from backup    stops the service, keeps a copy of the current data",
    "Update                 latest version, keeps settings and files",
    "Rollback               code AND data from right before the last Update",
    "Uninstall",
)


def interactive() -> int:
    menu = Menu()
    while True:
        values = read_env()
        page("Management panel")
        show_overview(values)
        choice = menu.choose("Menu", MAIN_ITEMS)
        if choice is None:
            clear()
            return 0
        if choice == 0:
            live_dashboard(values)
        elif choice == 1:
            page("Connectivity check")
            show_connectivity(values)
            menu.pause()
        elif choice == 2:
            files_menu(menu)
        elif choice == 3:
            bots_menu(menu)
        elif choice == 4:
            server_menu(menu)
        elif choice == 5:
            page("Logs  (Ctrl+C to return)")
            try:
                subprocess.call(["journalctl", "-u", SERVICE, "-n", "100", "-f", "--no-pager", "-o", "cat"])
            except KeyboardInterrupt:
                pass
        elif choice == 6:
            service_menu(menu)
        elif choice == 7:
            page("Backup")
            target = backup_now(values)
            if target:
                done(f"{target} ({human(target.stat().st_size)})")
                warn("it contains bot-tokens.key, files-secret.key (download-link signing key), AND "
                    "blobs-secret.key (if ZM_ENCRYPT_BLOBS is on -- the key every stored file is "
                    "encrypted with): keep it private and off this server; anyone with this archive "
                    "can decrypt every connected bot's token, forge valid download links, AND decrypt "
                    "every stored file")
            menu.pause()
        elif choice == 8:
            page("Export encrypted backup")
            note("this makes a fresh backup (like \"Backup now\") and ALSO an encrypted copy of "
                "it, safe to copy off this server even over an untrusted channel")
            result = export_encrypted_backup(menu, values)
            if result:
                encrypted, plaintext = result
                done(f"{encrypted} ({human(encrypted.stat().st_size)})")
                note("copy this .enc file off the server now; decrypt it later with your saved "
                    "private key (see docs/ARCHITECTURE.md for the decrypt steps)")
                warn(f"the plaintext backup this was made from is STILL on disk at {plaintext} "
                    "and holds the same secrets (bot tokens, the download-link signing key) -- "
                    "it is kept for Rollback and is NOT deleted automatically; delete it yourself "
                    "once the .enc copy above is safely stored off this server, if you want to")
            menu.pause()
        elif choice == 9:
            restore_menu(menu, values)
        elif choice == 10:
            page("Update")
            if menu.confirm("Update now? Settings and files are kept"):
                pre_update_backup(values)
                return subprocess.call(["bash", str(APP_DIR / "install.sh"), "--update"])
        elif choice == 11:
            page("Rollback")
            archive = latest_pre_update_backup()
            if archive is None:
                fail("no pre-update backup was found (Update makes one automatically before it runs)")
            elif menu.confirm(f"Roll back code and data to {archive.name}? The service will be "
                              "stopped; changes made since that Update are kept aside, not merged"):
                rollback_code_and_data(values, archive)
            menu.pause()
        elif choice == 12:
            page("Uninstall")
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
    sub.add_parser("dashboard", help="live dashboard (Ctrl+C to exit)")
    logs = sub.add_parser("logs", help="service logs (tokens are redacted)")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("-n", "--lines", type=int, default=200)
    sub.add_parser("restart", help="restart the service")
    backup = sub.add_parser("backup", help="verified backup to /var/backups/ziko-media; "
                                           "'backup verify FILE' re-checks an archive (read-only)")
    backup.add_argument("action", nargs="?", choices=["verify"], help="verify an existing archive")
    backup.add_argument("file", nargs="?", metavar="FILE", help="archive to verify")
    backup.add_argument("--scheduled", action="store_true", help="run by the systemd timer")
    backup.add_argument("--json", action="store_true", help="machine-readable verify result")
    sub.add_parser("update", help="update to the latest code (keeps settings and data)")
    rollback = sub.add_parser("rollback", help="undo the last update: code AND data from just before it")
    rollback.add_argument("--yes", action="store_true", help="required: confirms the rollback")
    sub.add_parser("version", help="show the version")
    decrypt = sub.add_parser(
        "decrypt-backup",
        help="decrypt a .tar.gz.enc export made by \"Export encrypted backup\" "
             "(run on YOUR OWN computer -- never on this server, and never needs root)")
    decrypt.add_argument("--in", dest="in_file", required=True, metavar="FILE.tar.gz.enc")
    decrypt.add_argument("--key", dest="key_file", required=True, metavar="PRIVATE_KEY.pem",
                         help="the private key PEM file you saved OFF this server when the export key was made")
    decrypt.add_argument("--out", dest="out_file", required=True, metavar="FILE.tar.gz")
    args = parser.parse_args(argv)

    if args.command == "version":
        print(f"ziko-media {__version__}")
        return 0
    if args.command == "decrypt-backup":
        try:
            decrypt_file(Path(args.in_file), Path(args.out_file), Path(args.key_file).read_bytes())
        except (BackupCryptoError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"decrypted to {args.out_file}")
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
            print(f"ZIKO Media {__version__} - service: {service_state()}")
        return cmd_status(values, data_dir(values), as_json=args.json, backup_dir=BACKUP_DIR)
    if args.command == "check":
        show_connectivity(values)
        return 0
    if args.command == "dashboard":
        live_dashboard(values)
        return 0
    if args.command == "logs":
        cmd = ["journalctl", "-u", SERVICE, "-n", str(args.lines), "--no-pager"] + (["-f"] if args.follow else [])
        return subprocess.call(cmd)
    if args.command == "restart":
        return restart_service()
    if args.command == "backup":
        if args.action == "verify":
            return cmd_backup_verify(args.file, as_json=args.json)
        target = backup_now(values, scheduled=args.scheduled)
        if target:
            print(target)
        return 0 if target else 1
    if args.command == "update":
        # Same as the menu's Update (1.6.2): a pre-update backup first, so `rollback` below and
        # the menu's Rollback always have the data from right before THIS update.
        if pre_update_backup(values) is None:
            print("error: the pre-update backup failed; update aborted", file=sys.stderr)
            return 1
        return subprocess.call(["bash", str(APP_DIR / "install.sh"), "--update"])
    if args.command == "rollback":
        archive = latest_pre_update_backup()
        if archive is None:
            print("error: no pre-update backup found (update makes one first)", file=sys.stderr)
            return 1
        if not args.yes:
            print(f"would roll back code and data to {archive.name}; re-run with --yes", file=sys.stderr)
            return 2
        return rollback_code_and_data(values, archive)
    return 0


if __name__ == "__main__":
    sys.exit(main())
