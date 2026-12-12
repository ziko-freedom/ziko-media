"""Files settings from environment variables (all optional; the feature is off by default).

    ZM_ENABLED            1 to enable (default 0)
    ZM_PUBLIC_URL         public base URL of the download server, e.g. https://files.example.com
    ZM_BIND               host:port of the built-in HTTP server (default 127.0.0.1:8095)
    ZM_DIR                blob storage directory (default <data dir>/files)
    ZM_BACKEND            storage backend (default and currently only: local)
    ZM_MAX_MB             web limit in MB: larger files stay in Telegram only (default 20, the public
                          Bot API getFile limit; up to 2000 with a local Bot API server).
                          0 = disabled: every file is delivered through Telegram only; nothing is
                          ever stored on this server or given a web download link.
    ZM_BOT_API_URL        local Bot API server, e.g. http://127.0.0.1:8081 (default: Telegram cloud)
    ZM_BOT_API_FILES      host directory of the local server's files (default <data dir>/bot-api)
    ZM_ENCRYPT_BLOBS      1 to encrypt NEW stored files at rest, AES-256-GCM, chunked (default 0 --
                          see zikomedia/blob_crypto.py). The key lives in <data dir>/blobs-secret.key,
                          generated once, and is inside every backup of that dir, so it does not yet
                          protect a stolen backup (planned for 1.7.0); losing it makes every blob
                          encrypted with it unreadable. Turning it off again later is safe: blobs
                          already encrypted stay readable as long as the key file is kept.
    ZM_DEFAULT_EXPIRY_DAYS  default file lifetime in days, 0 = never (default 30)
    ZM_MAX_EXPIRY_DAYS    upper bound for any expiry a tenant may set (default 365)
    ZM_TENANT_QUOTA_MB    default server storage per bot in MB, 0 = unlimited (default 2048)
    ZM_UPLOADS_PER_MINUTE uploads per user per minute (default 20)
    ZM_DOWNLOADS_PER_MINUTE  download requests per client IP per minute (default 120)
    ZM_MAX_PARALLEL_DOWNLOADS  concurrent downloads per client IP (default 4)
    ZM_TRUST_PROXY        1 when a reverse proxy on 127.0.0.1 sets X-Forwarded-For (default 1)
    ZM_CLEANUP_SECONDS    cleanup interval (default 600)
    ZM_ENABLE_MANUAL_PAYMENT  1 to allow manual card-to-card payment (default 0 = OFF). Telegram's
                          Bot Developer Terms of Service require Stars for digital goods, not a
                          direct bank transfer, so this stays off unless an operator deliberately
                          opts back in -- even if ZM_CARD_NUMBER/ZM_CARD_HOLDER are also set.
    ZM_CARD_NUMBER        card-to-card payment card number shown to an owner upgrading a plan (default empty = payment flow hidden; also requires ZM_ENABLE_MANUAL_PAYMENT=1)
    ZM_CARD_HOLDER        name shown alongside ZM_CARD_NUMBER (default empty)
    ZM_KEYS_DIR           per-user key store written by 1.7.0 (default /etc/ziko-media/keys, kept
                          outside the data dir so backups never contain it). 1.6.4 only reads it.
"""
from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zikomedia.numbers import is_int, is_uint

TELEGRAM_GETFILE_LIMIT_MB = 20
LOCAL_BOT_API_LIMIT_MB = 2000


class FilesConfigError(ValueError):
    """Invalid files configuration (never contains secret values)."""


@dataclass(frozen=True, slots=True)
class FilesConfig:
    enabled: bool
    public_url: str
    bind_host: str
    bind_port: int
    storage_dir: Path
    db_path: Path
    backend: str = "local"
    max_file_mb: int = TELEGRAM_GETFILE_LIMIT_MB
    default_expiry_days: int = 30
    max_expiry_days: int = 365
    tenant_quota_mb: int = 2048
    uploads_per_minute: int = 20
    downloads_per_minute: int = 120
    max_parallel_downloads: int = 4
    trust_proxy: bool = True
    trusted_proxies: tuple[str, ...] = ("127.0.0.1/32", "::1/128")
    cleanup_seconds: int = 600
    secret_key: bytes = field(default=b"", repr=False)
    bot_api_url: str = ""
    bot_api_files: Path | None = None
    encrypt_blobs: bool = False
    # None unless encrypt_blobs is True (see FilesConfig.from_env / with_secret) -- the 32-byte
    # AES-256 key loaded from blobs-secret.key, same lifecycle as secret_key/files-secret.key.
    blob_key: bytes = field(default=b"", repr=False)
    manual_payment_enabled: bool = False
    card_number: str = ""
    card_holder: str = ""
    # Per-user data keys written by 1.7.0 (zikomedia/keystore.py). Outside the data directory on
    # purpose, so backups never contain it. 1.6.4 only reads it, and only if it exists.
    keys_dir: Path = Path("/etc/ziko-media/keys")

    @property
    def manual_payment_configured(self) -> bool:
        """True only when the operator has BOTH turned on manual card-to-card payment (kill
        switch, default off -- Telegram requires Stars for digital goods, so this path is
        off unless an operator deliberately opts back in) AND configured a card number."""
        return self.manual_payment_enabled and bool(self.card_number)

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def web_links(self) -> bool:
        """W-01 (1.6.7): browser download links are given out only for a public https address.
        The default ZM_PUBLIC_URL (http://127.0.0.1:8095) is unreachable for anyone else, so it
        used to produce broken "direct download" links; Telegram delivery is unaffected."""
        return self.telegram_url_buttons

    @property
    def web_links_reason(self) -> str:
        if self.web_links:
            return "on"
        host = (urlsplit(self.public_url).hostname or "").lower()
        if host in {"localhost", "127.0.0.1", "::1"}:
            return "off: ZM_PUBLIC_URL is not set to a public address (Telegram delivery only)"
        return "off: ZM_PUBLIC_URL must start with https:// (Telegram delivery only)"

    @property
    def telegram_url_buttons(self) -> bool:
        """Telegram rejects inline URL buttons that point to localhost."""
        host = (urlsplit(self.public_url).hostname or "").lower()
        return self.public_url.startswith("https://") and host not in {"localhost", "127.0.0.1", "::1"}

    @classmethod
    def from_env(cls, environ: Mapping[str, str], *, data_dir: Path) -> FilesConfig:
        def get(name: str, default: str) -> str:
            return (environ.get(name) or default).strip()

        def integer(name: str, default: int, low: int, high: int) -> int:
            raw = get(name, str(default))
            if not is_int(raw):
                raise FilesConfigError(f"{name} must be an integer")
            value = int(raw)
            if not low <= value <= high:
                raise FilesConfigError(f"{name} must be between {low} and {high}")
            return value

        enabled = get("ZM_ENABLED", "0") == "1"
        public_url = get("ZM_PUBLIC_URL", "http://127.0.0.1:8095").rstrip("/")
        parts = urlsplit(public_url)
        local = (parts.hostname or "") in {"localhost", "127.0.0.1", "::1"}
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.query or parts.fragment:
            raise FilesConfigError("ZM_PUBLIC_URL must be an http(s) base URL")
        if enabled and parts.scheme != "https" and not local:
            raise FilesConfigError("ZM_PUBLIC_URL must use https:// for a public host")
        bind = get("ZM_BIND", "127.0.0.1:8095")
        host, sep, port = bind.rpartition(":")
        if not sep or not is_uint(port) or not host or not 1 <= int(port) <= 65535:
            raise FilesConfigError("ZM_BIND must be host:port")
        backend = get("ZM_BACKEND", "local")
        if backend != "local":
            raise FilesConfigError("ZM_BACKEND: only 'local' is available")
        storage_dir = Path(get("ZM_DIR", str(data_dir / "files"))).expanduser()
        bot_api_url = get("ZM_BOT_API_URL", "").rstrip("/")
        if bot_api_url:
            api = urlsplit(bot_api_url)
            if api.scheme not in {"http", "https"} or not api.hostname or api.path not in ("", "/"):
                raise FilesConfigError("ZM_BOT_API_URL must be like http://127.0.0.1:8081")
        web_cap = LOCAL_BOT_API_LIMIT_MB if bot_api_url else TELEGRAM_GETFILE_LIMIT_MB
        default_expiry = integer("ZM_DEFAULT_EXPIRY_DAYS", 30, 0, 3650)
        max_expiry = integer("ZM_MAX_EXPIRY_DAYS", 365, 1, 3650)
        if default_expiry > max_expiry:
            raise FilesConfigError("ZM_DEFAULT_EXPIRY_DAYS exceeds ZM_MAX_EXPIRY_DAYS")
        # Kill switch, default OFF: Telegram requires Stars for digital goods, so manual
        # card-to-card payment stays disabled unless an operator deliberately opts back in,
        # even if ZM_CARD_NUMBER/ZM_CARD_HOLDER are already set from an earlier version.
        manual_payment_enabled = get("ZM_ENABLE_MANUAL_PAYMENT", "0") == "1"
        # S10 of the 1.6.0 review: blobs sat on disk as plain bytes. Opt-in (default OFF) until
        # 1.7.0 moves the key out of the data dir/backups (F-08 of the 1.6.1 audit) and adds
        # authenticated headers (F-12): today the key travels inside every backup next to the
        # files it protects, and a rollback to 1.6.0 cannot read encrypted blobs at all.
        encrypt_blobs = get("ZM_ENCRYPT_BLOBS", "0") == "1"
        card_number = "".join(get("ZM_CARD_NUMBER", "").split())  # digits/dashes; spaces just for display
        if card_number and (len(card_number) > 32 or not all(ch.isdigit() or ch == "-" for ch in card_number)):
            raise FilesConfigError("ZM_CARD_NUMBER must contain only digits and dashes (max 32 characters)")
        card_holder = " ".join(get("ZM_CARD_HOLDER", "").split())
        if len(card_holder) > 64:
            raise FilesConfigError("ZM_CARD_HOLDER must be at most 64 characters")
        return cls(
            enabled=enabled,
            public_url=public_url,
            bind_host=host.strip("[]"),
            bind_port=int(port),
            storage_dir=storage_dir,
            db_path=data_dir / "files.sqlite3",
            backend=backend,
            max_file_mb=min(integer("ZM_MAX_MB", web_cap, 0, LOCAL_BOT_API_LIMIT_MB), web_cap),
            default_expiry_days=default_expiry,
            max_expiry_days=max_expiry,
            tenant_quota_mb=integer("ZM_TENANT_QUOTA_MB", 2048, 0, 10_000_000),
            bot_api_url=bot_api_url,
            bot_api_files=Path(get("ZM_BOT_API_FILES", str(data_dir / "bot-api"))).expanduser(),
            uploads_per_minute=integer("ZM_UPLOADS_PER_MINUTE", 20, 1, 1000),
            downloads_per_minute=integer("ZM_DOWNLOADS_PER_MINUTE", 120, 1, 100_000),
            max_parallel_downloads=integer("ZM_MAX_PARALLEL_DOWNLOADS", 4, 1, 100),
            trust_proxy=get("ZM_TRUST_PROXY", "1") == "1",
            trusted_proxies=_networks(get("ZM_TRUSTED_PROXIES", "127.0.0.1/32,::1/128")),
            cleanup_seconds=integer("ZM_CLEANUP_SECONDS", 600, 30, 86400),
            encrypt_blobs=encrypt_blobs,
            manual_payment_enabled=manual_payment_enabled,
            card_number=card_number,
            card_holder=card_holder,
            keys_dir=Path(get("ZM_KEYS_DIR", "/etc/ziko-media/keys")).expanduser(),
        )

    def with_secret(self, key: bytes) -> FilesConfig:
        from dataclasses import replace
        return replace(self, secret_key=key)

    def with_blob_key(self, key: bytes) -> FilesConfig:
        from dataclasses import replace
        return replace(self, blob_key=key)


def _networks(raw: str) -> tuple[str, ...]:
    import ipaddress
    nets = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(str(ipaddress.ip_network(part, strict=False)))
        except ValueError:
            raise FilesConfigError(f"ZM_TRUSTED_PROXIES has an invalid network: {part!r}") from None
    return tuple(nets)


def load_or_create_secret(path: Path) -> bytes:
    """HMAC key for download grants (created once, 0600, never logged)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(secrets.token_hex(32))
            stream.flush()
            os.fsync(stream.fileno())
    os.chmod(path, 0o600)
    raw = path.read_text(encoding="ascii").strip()
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        raise FilesConfigError("files secret key file is invalid") from None
    if len(key) < 32:
        raise FilesConfigError("files secret key file is invalid")
    return key
