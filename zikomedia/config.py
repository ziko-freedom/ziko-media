"""Files settings from environment variables (all optional; the feature is off by default).

    ZM_ENABLED            1 to enable (default 0)
    ZM_PUBLIC_URL         public base URL of the download server, e.g. https://files.example.com
    ZM_BIND               host:port of the built-in HTTP server (default 127.0.0.1:8095)
    ZM_DIR                blob storage directory (default <data dir>/files)
    ZM_BACKEND            storage backend (default and currently only: local)
    ZM_MAX_MB             global maximum file size in MB (default 20, the Bot API getFile limit)
    ZM_DEFAULT_EXPIRY_DAYS  default file lifetime in days, 0 = never (default 30)
    ZM_MAX_EXPIRY_DAYS    upper bound for any expiry a tenant may set (default 365)
    ZM_TENANT_QUOTA_MB    default storage quota per tenant in MB (default 2048)
    ZM_UPLOADS_PER_MINUTE uploads per user per minute (default 20)
    ZM_DOWNLOADS_PER_MINUTE  download requests per client IP per minute (default 120)
    ZM_MAX_PARALLEL_DOWNLOADS  concurrent downloads per client IP (default 4)
    ZM_TRUST_PROXY        1 when a reverse proxy on 127.0.0.1 sets X-Forwarded-For (default 1)
    ZM_CLEANUP_SECONDS    cleanup interval (default 600)
"""
from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

TELEGRAM_GETFILE_LIMIT_MB = 20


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

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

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
            if not raw.lstrip("-").isdigit():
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
        if not sep or not port.isdigit() or not host or not 1 <= int(port) <= 65535:
            raise FilesConfigError("ZM_BIND must be host:port")
        backend = get("ZM_BACKEND", "local")
        if backend != "local":
            raise FilesConfigError("ZM_BACKEND: only 'local' is available")
        storage_dir = Path(get("ZM_DIR", str(data_dir / "files"))).expanduser()
        default_expiry = integer("ZM_DEFAULT_EXPIRY_DAYS", 30, 0, 3650)
        max_expiry = integer("ZM_MAX_EXPIRY_DAYS", 365, 1, 3650)
        if default_expiry > max_expiry:
            raise FilesConfigError("ZM_DEFAULT_EXPIRY_DAYS exceeds ZM_MAX_EXPIRY_DAYS")
        return cls(
            enabled=enabled,
            public_url=public_url,
            bind_host=host.strip("[]"),
            bind_port=int(port),
            storage_dir=storage_dir,
            db_path=data_dir / "files.sqlite3",
            backend=backend,
            max_file_mb=integer("ZM_MAX_MB", TELEGRAM_GETFILE_LIMIT_MB, 1, 4000),
            default_expiry_days=default_expiry,
            max_expiry_days=max_expiry,
            tenant_quota_mb=integer("ZM_TENANT_QUOTA_MB", 2048, 1, 10_000_000),
            uploads_per_minute=integer("ZM_UPLOADS_PER_MINUTE", 20, 1, 1000),
            downloads_per_minute=integer("ZM_DOWNLOADS_PER_MINUTE", 120, 1, 100_000),
            max_parallel_downloads=integer("ZM_MAX_PARALLEL_DOWNLOADS", 4, 1, 100),
            trust_proxy=get("ZM_TRUST_PROXY", "1") == "1",
            trusted_proxies=_networks(get("ZM_TRUSTED_PROXIES", "127.0.0.1/32,::1/128")),
            cleanup_seconds=integer("ZM_CLEANUP_SECONDS", 600, 30, 86400),
        )

    def with_secret(self, key: bytes) -> FilesConfig:
        from dataclasses import replace
        return replace(self, secret_key=key)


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
