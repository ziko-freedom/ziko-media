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
    (6, """
-- Manual, admin-activated subscription plans (card-to-card payment: the owner sends a receipt
-- photo, an admin reviews it and activates/renews the plan by hand -- no payment gateway).
-- Only quota_mb and default_expiry_days are wired into enforcement (store.py::TenantFiles);
-- max_file_mb and per_user_quota_mb are kept here for display only in this first step, since
-- their existing tenant_settings columns have no "unset" state distinguishable from "admin
-- chose unlimited" (0 NOT NULL default) and changing that would alter behaviour for every
-- tenant that never touched those fields -- a separate, explicit migration if ever wired in.
CREATE TABLE plans (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    max_file_mb INTEGER NOT NULL DEFAULT 0 CHECK (max_file_mb >= 0),
    quota_mb INTEGER NOT NULL DEFAULT 0 CHECK (quota_mb >= 0),
    per_user_quota_mb INTEGER NOT NULL DEFAULT 0 CHECK (per_user_quota_mb >= 0),
    default_expiry_days INTEGER NOT NULL DEFAULT 0 CHECK (default_expiry_days >= 0),
    price_toman INTEGER NOT NULL DEFAULT 0 CHECK (price_toman >= 0),
    duration_days INTEGER NOT NULL DEFAULT 30 CHECK (duration_days >= 0),  -- 0 = never expires
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL
);
-- One active plan per tenant; re-activating (renewal or a different plan) replaces this row.
CREATE TABLE tenant_plan (
    tenant_id INTEGER PRIMARY KEY CHECK (tenant_id >= 0),
    plan_id INTEGER NOT NULL REFERENCES plans(id),
    activated_at TEXT NOT NULL,
    expires_at TEXT,  -- NULL = never expires
    activated_by INTEGER NOT NULL
);
CREATE TABLE payment_receipts (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL CHECK (tenant_id >= 0),
    requested_by INTEGER NOT NULL,
    plan_id INTEGER NOT NULL REFERENCES plans(id),
    amount_toman INTEGER NOT NULL CHECK (amount_toman >= 0),
    photo_file_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    submitted_at TEXT NOT NULL,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_receipts_status ON payment_receipts (status, submitted_at);
CREATE INDEX ix_receipts_tenant ON payment_receipts (tenant_id, submitted_at);
"""),
    (7, """
-- Indexed substring search over files.name, replacing the full per-tenant scan that
-- `LIKE '%...%'` required (the leading wildcard makes the ix_files_tenant index useless for the
-- name itself). The 'trigram' FTS5 tokenizer (SQLite >= 3.34) is chosen specifically because it
-- supports genuine substring matching -- same semantics as the LIKE query it replaces, including
-- underscores and non-ASCII (Persian) names -- unlike the default word tokenizers, which split on
-- word boundaries and would silently change what a search matches.
-- 'content' + 'content_rowid' make this an external-content table: no separate copy of the name
-- is stored, only the trigram index; the triggers below keep it in sync with every INSERT,
-- UPDATE and DELETE on `files` (soft-deletes only touch deleted_at, so they fire an UPDATE that
-- reinserts the same name -- harmless, not a bug). store.py only queries this for terms of 3+
-- characters: the trigram tokenizer itself has no matches below that length, so shorter terms
-- keep using the original LIKE path to avoid silently losing results.
CREATE VIRTUAL TABLE files_fts USING fts5(name, tokenize='trigram', content='files', content_rowid='id');
INSERT INTO files_fts(rowid, name) SELECT id, name FROM files;
CREATE TRIGGER files_fts_ai AFTER INSERT ON files BEGIN
  INSERT INTO files_fts(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER files_fts_ad AFTER DELETE ON files BEGIN
  INSERT INTO files_fts(files_fts, rowid, name) VALUES('delete', old.id, old.name);
END;
CREATE TRIGGER files_fts_au AFTER UPDATE ON files BEGIN
  INSERT INTO files_fts(files_fts, rowid, name) VALUES('delete', old.id, old.name);
  INSERT INTO files_fts(rowid, name) VALUES (new.id, new.name);
END;
"""),
    (8, """
-- Whether an owner has already been PUSHED a warning (not just shown it in the web panel) that
-- this file is about to expire. Reset to 0 whenever the expiry changes (store.py::set_file_expiry)
-- so a renewed file can warn again later; a brand new file's default (0) needs no special case
-- since it has never been warned about either.
ALTER TABLE files ADD COLUMN expiry_notice_sent INTEGER NOT NULL DEFAULT 0 CHECK (expiry_notice_sent IN (0, 1));
CREATE INDEX ix_files_expiry_notice ON files (expires_at) WHERE deleted_at IS NULL AND expiry_notice_sent = 0;
"""),
    (9, """
-- The language a bot's user-facing messages are shown in (zikomedia/i18n.py). 'fa' is the
-- default so every existing tenant and every new one with no explicit choice keeps EXACTLY
-- today's behaviour (all strings were Persian before this column existed) -- this is a direct
-- stored choice, not a fallback like quota_mb/default_expiry_days, since there is no
-- "unset vs explicitly fa" distinction that matters here.
ALTER TABLE tenant_settings ADD COLUMN language TEXT NOT NULL DEFAULT 'fa' CHECK (language IN ('fa', 'en'));
"""),
    (10, """
-- Telegram's file_unique_id identifies the same underlying photo content across re-sends, chats
-- and even different bots -- unlike file_id (already stored in photo_file_id), which can change
-- for the same photo and is NOT a safe duplicate key. NULL for every receipt submitted before
-- this column existed (never backfilled: the original photo is no longer available to recompute
-- it from) -- find_receipts_by_photo() below treats NULL as "nothing to compare", exactly like
-- every other platform default/fallback NULL in this schema.
ALTER TABLE payment_receipts ADD COLUMN photo_unique_id TEXT;
-- Finds every other receipt (any tenant, any status) for the same photo, regardless of which
-- bot or tenant it was sent to -- a receipt reused across tenants is the exact risk this guards.
CREATE INDEX ix_receipts_photo_unique_id ON payment_receipts (photo_unique_id) WHERE photo_unique_id IS NOT NULL;
"""),
    (11, """
-- Public-facing content reports: anyone viewing a download link's landing page (web.py::landing)
-- can flag the file, with no login required -- same trust level as submitting a download
-- password, rate-limited the same way. Resolving a report never deletes the file by itself
-- (that stays a deliberate, separate action by the bot owner/admin via the existing files
-- panel): this table only tracks the report itself and whether someone has looked at it.
CREATE TABLE content_reports (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    link_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    reporter_client TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved', 'dismissed')),
    reported_at TEXT NOT NULL,
    resolved_by INTEGER,
    resolved_at TEXT
);
CREATE INDEX ix_reports_status ON content_reports (status, reported_at);
CREATE INDEX ix_reports_tenant ON content_reports (tenant_id, status);
CREATE INDEX ix_reports_file ON content_reports (file_id);
"""),
    (12, """
-- SHA-256 of the receipt photo's actual bytes, as a SECOND duplicate-detection key alongside
-- photo_unique_id (migration 10). file_unique_id only catches a re-send of the exact same
-- Telegram message/file; it changes if the same image is re-uploaded from a gallery or a fresh
-- screenshot is taken of it, which content hashing catches (finding #6 of the 1.6.0 review).
-- NULL for every receipt submitted before this column existed, and for a download that failed
-- at submission time -- find_receipts_by_photo() treats NULL the same way it already treats a
-- NULL photo_unique_id: nothing to compare, never blocks submission either way.
ALTER TABLE payment_receipts ADD COLUMN photo_sha256 TEXT;
CREATE INDEX ix_receipts_photo_sha256 ON payment_receipts (photo_sha256) WHERE photo_sha256 IS NOT NULL;
-- Reversible "on hold" state for a file after enough DISTINCT public reports (web.py::report,
-- finding F-02 of the 1.6.1 audit): while set, every link to the file resolves to "held"; an
-- owner/admin releasing it (or dismissing the reports) clears it and the links work again
-- unchanged. NULL = not held, which is every existing file.
ALTER TABLE files ADD COLUMN held_at TEXT;
"""),
    (13, """
-- 1.6.4 bridge (docs/DESIGN-1.7.0.md): the tables 1.7.0 writes, created EMPTY here so a rollback
-- from 1.7.0 to 1.6.4 needs no schema change. Nothing in 1.6.4 inserts into them.
-- Persistent job queue (uploads, re-encryption, user deletion, campaigns).
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    tenant_id INTEGER,
    payload TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'paused', 'done', 'failed', 'cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_run_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_until TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX ix_jobs_ready ON jobs (state, next_run_at);
-- Full user-data deletion requests. user_ref is a keyed hash, never the Telegram user id.
CREATE TABLE deletion_requests (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL CHECK (tenant_id >= 0),
    user_ref TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'running', 'done', 'failed', 'cancelled')),
    counts TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    done_at TEXT
);
CREATE INDEX ix_deletion_requests_state ON deletion_requests (state, created_at);
-- Which user each per-user data key belongs to. NO key material here (that lives in the key
-- store outside the data dir, zikomedia/keystore.py): only the id, owner and KEK fingerprint.
CREATE TABLE key_refs (
    key_id TEXT PRIMARY KEY CHECK (length(key_id) = 32),
    tenant_id INTEGER NOT NULL CHECK (tenant_id >= 0),
    user_id INTEGER NOT NULL,
    kek_fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL,
    destroyed_at TEXT
);
CREATE INDEX ix_key_refs_owner ON key_refs (tenant_id, user_id);
"""),
)

LATEST = MIGRATIONS[-1][0]
