"""Versioned schema of files.sqlite3.

Each entry upgrades the schema by exactly one version and runs in one transaction; the version
is PRAGMA user_version. Never edit a released migration: append a new one.

Scopes: tenant_id 0 is the master bot, tenant_id > 0 is a child bot (its Telegram bot ID).
Panel sessions use scope -1 for platform administrators (all tenants).
"""
from __future__ import annotations

MASTER_SCOPE = -1

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, """
CREATE TABLE tenant_settings (
    tenant_id INTEGER PRIMARY KEY CHECK (tenant_id >= 0),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    suspended INTEGER NOT NULL DEFAULT 0 CHECK (suspended IN (0, 1)),
    upload_policy TEXT NOT NULL DEFAULT 'owner' CHECK (upload_policy IN ('owner', 'everyone')),
    max_file_mb INTEGER CHECK (max_file_mb IS NULL OR max_file_mb > 0),
    default_expiry_days INTEGER CHECK (default_expiry_days IS NULL OR default_expiry_days >= 0),
    quota_mb INTEGER CHECK (quota_mb IS NULL OR quota_mb > 0),
    brand_name TEXT NOT NULL DEFAULT '',
    delete_original INTEGER NOT NULL DEFAULT 1 CHECK (delete_original IN (0, 1)),
    updated_at TEXT NOT NULL
);
CREATE TABLE blobs (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL CHECK (tenant_id >= 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    size INTEGER NOT NULL CHECK (size >= 0),
    storage_key TEXT NOT NULL,
    refcount INTEGER NOT NULL DEFAULT 0 CHECK (refcount >= 0),
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, sha256)
);
CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL CHECK (tenant_id >= 0),
    uploader_id INTEGER NOT NULL,
    blob_id INTEGER NOT NULL,  -- blobs.id; the blob row is removed once no live file uses it
    tg_unique_id TEXT,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    kind TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    created_at TEXT NOT NULL,
    expires_at TEXT,
    deleted_at TEXT,
    downloads INTEGER NOT NULL DEFAULT 0,
    bytes_served INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_files_tenant ON files (tenant_id, deleted_at, created_at);
CREATE INDEX ix_files_unique ON files (tenant_id, tg_unique_id);
CREATE INDEX ix_files_expiry ON files (expires_at) WHERE deleted_at IS NULL;
CREATE TABLE links (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL CHECK (tenant_id >= 0),
    file_id INTEGER NOT NULL REFERENCES files(id),
    token_hash TEXT NOT NULL UNIQUE,
    password_hash TEXT,
    expires_at TEXT,
    max_downloads INTEGER CHECK (max_downloads IS NULL OR max_downloads > 0),
    downloads INTEGER NOT NULL DEFAULT 0,
    revoked_at TEXT,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX ix_links_file ON links (tenant_id, file_id);
CREATE TABLE downloads (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    link_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    client TEXT NOT NULL,
    bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL
);
CREATE INDEX ix_downloads_tenant ON downloads (tenant_id, at);
CREATE TABLE users (
    tenant_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    uploads INTEGER NOT NULL DEFAULT 0,
    banned INTEGER NOT NULL DEFAULT 0 CHECK (banned IN (0, 1)),
    PRIMARY KEY (tenant_id, user_id)
);
CREATE TABLE audit (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
CREATE INDEX ix_audit_tenant ON audit (tenant_id, at);
CREATE TABLE login_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    scope INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE TABLE sessions (
    id_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    scope INTEGER NOT NULL,
    csrf TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    revoked_at TEXT,
    client TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_sessions_user ON sessions (user_id);
"""),
)

LATEST = MIGRATIONS[-1][0]
