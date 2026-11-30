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
    (2, """
-- Telegram copy of every file (delivery inside Telegram, files above the web limit) and
-- where its bytes live: 'local' (blob on this server) or 'telegram' (no blob, Telegram only).
ALTER TABLE files ADD COLUMN tg_file_id TEXT;
ALTER TABLE files ADD COLUMN storage TEXT NOT NULL DEFAULT 'local';
-- One link for several files (group upload). Single-file links have no rows here.
CREATE TABLE link_files (
    link_id INTEGER NOT NULL,
    tenant_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (link_id, position)
);
CREATE INDEX ix_link_files_file ON link_files (tenant_id, file_id);
-- tenant_settings is rebuilt: quota_mb 0 = unlimited, max_file_mb NULL/0 = unlimited,
-- plus copy protection and automatic deletion of delivered files.
CREATE TABLE tenant_settings_v2 (
    tenant_id INTEGER PRIMARY KEY CHECK (tenant_id >= 0),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    suspended INTEGER NOT NULL DEFAULT 0 CHECK (suspended IN (0, 1)),
    upload_policy TEXT NOT NULL DEFAULT 'owner' CHECK (upload_policy IN ('owner', 'everyone')),
    max_file_mb INTEGER CHECK (max_file_mb IS NULL OR max_file_mb >= 0),
    default_expiry_days INTEGER CHECK (default_expiry_days IS NULL OR default_expiry_days >= 0),
    quota_mb INTEGER CHECK (quota_mb IS NULL OR quota_mb >= 0),
    brand_name TEXT NOT NULL DEFAULT '',
    delete_original INTEGER NOT NULL DEFAULT 1 CHECK (delete_original IN (0, 1)),
    protect_content INTEGER NOT NULL DEFAULT 0 CHECK (protect_content IN (0, 1)),
    autodelete_seconds INTEGER NOT NULL DEFAULT 0 CHECK (autodelete_seconds >= 0),
    updated_at TEXT NOT NULL
);
INSERT INTO tenant_settings_v2 (tenant_id, enabled, suspended, upload_policy, max_file_mb,
    default_expiry_days, quota_mb, brand_name, delete_original, updated_at)
    SELECT tenant_id, enabled, suspended, upload_policy, max_file_mb, default_expiry_days, quota_mb,
           brand_name, delete_original, updated_at FROM tenant_settings;
DROP TABLE tenant_settings;
ALTER TABLE tenant_settings_v2 RENAME TO tenant_settings;
-- Channels a user must join before a file is delivered in Telegram.
CREATE TABLE required_channels (
    tenant_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    invite_url TEXT NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, chat_id)
);
-- Delivered messages to delete later (survives restarts).
CREATE TABLE scheduled_deletes (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    delete_at TEXT NOT NULL
);
CREATE INDEX ix_scheduled_deletes_due ON scheduled_deletes (tenant_id, delete_at);
"""),
    (3, """
-- Lookups the hot paths actually run: releasing a blob by id, a bot's own files by uploader
-- (per-user quota, "my files"), and sweeping expired panel sessions.
CREATE INDEX ix_files_blob ON files (blob_id);
CREATE INDEX ix_files_tenant_uploader ON files (tenant_id, uploader_id) WHERE deleted_at IS NULL;
CREATE INDEX ix_sessions_expires ON sessions (expires_at);
-- Per-user upload quota in "everyone" bots (bytes, not just the whole bot's quota). 0 = unlimited.
ALTER TABLE tenant_settings ADD COLUMN per_user_quota_mb INTEGER NOT NULL DEFAULT 0;
"""),
    (4, """
-- Whether a file's name was made up by us (no real filename from Telegram, e.g. a photo, voice
-- note or sticker) rather than coming from the sender. Lets delivery skip a useless caption.
ALTER TABLE files ADD COLUMN auto_named INTEGER NOT NULL DEFAULT 0 CHECK (auto_named IN (0, 1));
"""),
    (5, """
-- A recipient's public like/dislike on a delivered file. One row per user: clicking the same
-- reaction again removes it; clicking the other one replaces it.
CREATE TABLE file_reactions (
    tenant_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    reaction TEXT NOT NULL CHECK (reaction IN ('like', 'dislike')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, file_id, user_id)
);
CREATE INDEX ix_file_reactions_file ON file_reactions (tenant_id, file_id);
"""),
)

LATEST = MIGRATIONS[-1][0]
