# ZIKO Media architecture

* `zikomedia/main.py` — master bot process: registry, child manager, files controller, dispatcher.
* `zikomedia/master.py` — master menu, step-by-step child bot connection (token validated with
  `getMe`, message deleted, token Fernet-encrypted), per-owner bot management, platform-admin
  plan/receipt review, and the platform-wide language switch (admin-only, affects every user of
  the master bot; stored outside the files database in `platform-language.json` so it still works
  even when the files service itself is disabled).
* `zikomedia/runner.py` + `child.py` — one long-polling task and dispatcher per child bot,
  restart with backoff, disabled automatically when Telegram rejects the token.
* `zikomedia/registry.py` — `bots.sqlite3`; a bot belongs to exactly one owner.
* `zikomedia/i18n.py` — two-language (`fa`/`en`) text catalog with `t(key, lang, **kwargs)`;
  double fallback (unknown language -> `fa`, missing key -> the key itself), never raises. Covers
  the master bot's own screens (welcome/help, "my bots", bot card, language switch) and each child
  bot's end-user upload/delivery messages (`bot.py`, `delivery.py`) via the *per-tenant*
  `tenant_settings.language` column -- independent of the platform-wide switch above.
  `setup_panel.py` (owner admin wizard) and the plan/payment flow are intentionally Persian-only.
* Files service (tenant 0 = master bot, tenant N = child bot ID):
  `config`, `runtime_config` (values chosen in `/files_setup`), `migrations` (`files.sqlite3`,
  `PRAGMA user_version`, 12 versions), `store` (`TenantFiles` binds every query to one tenant;
  `FileStore` holds platform-level tables with no implicit tenant scope), `backend`
  (content-addressed local storage, streamed + atomic writes), `ingest` (Telegram -> storage),
  `bot` (upload/`/files`/`/panel`), `web` (download pages with Range + web panel + public content
  report form), `service` (live start/stop, cleanup loop, expiry-push notifications), `setup_panel`
  (wizard in the master bot: settings, plans, receipt review, pending content reports).

Telegram `file_id`s are never treated as storage: `getFile` links expire and the public Bot API
serves at most 20 MB, so every file is copied once into permanent storage.

## Subscription plans & card-to-card payment

Manual, admin-activated plans -- no payment gateway. An admin defines plans (name, price, quota,
duration) in `setup_panel.py`; an owner picks one from the master bot and uploads a card-to-card
receipt photo; an admin reviews the receipt (approve/reject) with the photo shown inline. Approval
activates the plan on that tenant in a single transaction, so a crash between "receipt approved"
and "plan activated" cannot happen. A plan's quota/expiry act as defaults the owner can still
override (`FileStore.settings()` layers them in); `max_file_mb`/`per_user_quota_mb` instead act as
a hard ceiling on top of the owner's own setting (`tightest_cap()` picks the strictest non-zero
value) -- disabling a plan never retroactively shrinks a quota already granted, but a direct
change to a plan's ceiling does apply retroactively, since that is a platform limit rather than
something purchased. Receipts carry the photo's Telegram `file_unique_id`; submitting one that
matches another tenant's receipt (any status) only raises a warning for the reviewing admin --
it never blocks submission, since a past rejection may have been a mistake.

## Search

`files.name` is indexed with an FTS5 virtual table (`tokenize='trigram'`, external-content on
`files`, kept in sync by three triggers). Trigram tokenization matches substrings the way the
previous `LIKE '%...%'` did (e.g. `report_` still matches only `report_2026.pdf`, not
`reportX2026.pdf`), unlike FTS5's default word tokenizer. Trigram requires at least 3 characters;
`list_files()` falls back to the old `LIKE` scan for 1-2 character queries.

## Expiry push notifications

`service.py`'s cleanup loop (every 10 minutes) also scans for files expiring within 24 hours
(`files_expiring_soon`) and pushes one grouped message per tenant (max 10 files shown) through the
existing `PlatformHooks.notify_tenant` hook -- tenant 0 reaches every admin, tenant N reaches that
bot's real owner. `files.expiry_notice_sent` guards against repeat pushes and is cleared whenever
the expiry changes, so renewing a file's expiry re-arms the warning.

## Content reports

A public, login-free "report this file" link on the download landing page (same trust level as
the existing password form) records `tenant_id`/`file_id`/`link_id`/`reason`/`detail` and notifies
the tenant's owner via the same `notify_tenant` hook -- filing a report never deletes or disables
the file; a human reviews it on the web panel's `/panel/reports` page (`zikomedia/web.py`), not in
`setup_panel.py` (the Telegram-side settings bot has no reports screen). Rate-limited per-link and
per-client to deter abuse.


## Blob encryption at rest

Finding S10 of the 1.6.0 review: every stored file sat on disk as plain bytes -- anyone with
filesystem access to the data directory (a misconfigured backup target, a compromised
unprivileged process on a shared host, a stolen disk) could read every uploaded file directly.

`ZM_ENCRYPT_BLOBS` (default `0` in 1.6.x -- opt-in, see below) encrypts every NEW blob with AES-256-GCM, chunked (1 MiB
plaintext per chunk, `zikomedia/blob_crypto.py`) so `LocalBackend.read()` can still decrypt an
arbitrary byte range without reading the whole file first -- required for HTTP Range support in
`web.py::raw()` and for resumable downloads. Each chunk authenticates independently, so
corruption anywhere is detected (`BlobCryptoError`), never silently served.

The key lives in `<data dir>/blobs-secret.key` (0600), generated once the same way
`files-secret.key` already is. **Losing it makes every blob encrypted with it permanently
unreadable** -- same risk class as losing `bot-tokens.key` or `files-secret.key`, and it is
already included in every regular "Backup now" (and therefore in an encrypted export's plaintext
companion, see below). A blob written before this existed has no `ZMBLB` header and streams as
plain bytes regardless of this setting -- turning it on does not require migrating old files.

Why opt-in for now (1.6.1 audit, F-08/F-12): the key sits in the same data directory and the same
backups as the files it protects, so it does not yet protect a stolen backup; the `ZMBLB1` header
is not authenticated; and a rollback to 1.6.0 cannot read encrypted blobs at all. 1.7.0 moves the
key out of the data dir (KEK/DEK) before this becomes the default. Turning it OFF again is safe:
an existing `blobs-secret.key` is always loaded for reading (`LocalBackend(read_key=...)`), so
blobs written while it was on keep being served; only new uploads are stored plain.


## Public content reports and the automatic hold

Anyone with a download link can report the file (`/d/<token>/report`, rate-limited per link and
per address, public CSRF value). The owner and every platform admin are notified. When pending
reports from `REPORT_AUTO_HIDE_THRESHOLD` (3) **different** clients exist for one file (counted by
the pseudonymous `reporter_client` tag, so one client re-posting the form counts once), the file is
put **on hold** (`files.held_at`, migration 12): every link to it resolves to the `held` state
(HTTP 403, "temporarily unavailable while it is reviewed"), in Telegram and on the web. Nothing on
the links themselves changes. In `/panel/reports`, "release" lifts the hold and dismisses all
pending reports on that file; dismissing reports until fewer than the threshold remain also lifts
it; "disable link" and "delete file" act as before.


## Web pages and the CSP

Every response carries `default-src 'none'; script-src 'self'; style-src 'self'; ...`. There is
exactly one script, `/static/app.js` (`web.py::JS`): it copies the one-time panel login token from
the URL fragment (`#t=...`, never sent to the server or logged) into the login form, and asks for
confirmation on any `<form data-confirm="...">`. Inline `<script>` and `on*=` attributes are never
used (the CSP would silently block them); `tests/test_project.py` checks the source for both.


## Update and rollback

`sudo ziko-media update` makes a pre-update backup (kept outside the 14-slot rotation, newest 3),
records the running commit in `<data dir>/pre-update-commit.txt`, then checks out the newest
release tag and restarts. A newer release that changes the schema first writes
`files.sqlite3.pre-v<OLD>-upgrade.bak`.

* `sudo ziko-media rollback --yes` (or menu "Rollback"): stops the service, restores the
  pre-update backup (data from just before the update), then `install.sh --rollback` moves the
  code back and starts it. Changes made after the update are kept aside in the dated
  `*.pre-restore-*` copy of the data dir, not merged.
* `install.sh --rollback` alone (code only) and the automatic rollback after a failed update call
  `ensure_db_fits_code`: if the database is newer than the rolled-back code, the pre-migration
  snapshot is put back and the newer database is kept as `files.sqlite3.v<N>-rolled-back-<time>`.
* `install.sh` re-executes itself from a copy in `/tmp`, because `git reset --hard` rewrites the
  very file bash is reading.


## Encrypted backup export

`sudo ziko-media`'s regular "Backup now" (`cli.py::backup_now`) stays plaintext on purpose: it is
what the automatic pre-update backup and Rollback read unattended, and an encrypted local backup
would make that self-healing path unusable (the server has no way to hold a private key an
automated process could use, without also handing an attacker everything needed to decrypt it).

"Export encrypted backup" is a separate menu item for the copy meant to leave this server. It
makes a fresh plaintext backup exactly like "Backup now" (so Rollback is unaffected), then writes
an additional `.tar.gz.enc` file next to it using `zikomedia/backup_crypto.py`: hybrid RSA-4096 +
AES-256-GCM, built on the `cryptography` package already a dependency of this project (no new
system package, unlike age/gpg). The public key (`backup-public-key.pem`, world-readable: it can
only encrypt) lives in the backup directory; the matching private key is generated once, printed
to the terminal exactly once, and never written to any file on this server -- the operator must
save it elsewhere before the export proceeds.

To decrypt an exported `.tar.gz.enc` file, run this on YOUR OWN computer (never on the server),
with ZIKO Media installed (`pip install .` from a checkout of this repo, or just this package --
root/sudo is NOT required for this command) and the private key you saved as
`backup-private-key.pem`:

```bash
ziko-media decrypt-backup --in ziko-media-...tar.gz.enc --key backup-private-key.pem \
    --out ziko-media-decrypted.tar.gz
```

This is a thin wrapper over `zikomedia/backup_crypto.py::decrypt_file` (added in 1.6.1 -- in
1.6.0 this path existed in the code but no command ever called it, so the only documented way to
decrypt was a hand-typed Python snippet). It never needs to run on the server and never needs
root: `decrypt-backup` is handled before the root check in `cli.py::main`.

### Backup/export rotation

Both the regular "Backup now" (`ziko-media-<timestamp>.tar.gz`) and its encrypted export sibling
(`ziko-media-<timestamp>.tar.gz.enc`) are rotated together, oldest first, keeping `BACKUP_KEEP`
(14) most recent files in `/var/backups/ziko-media` combined. Before 1.6.1 the rotation glob only
matched the plain `.tar.gz` suffix, so `.enc` exports -- each one a copy of every secret in the
plaintext backup -- accumulated forever. "Export encrypted backup" also now tells the operator
the exact path of the plaintext backup it was built from, which is NOT deleted automatically (it
is kept for Rollback) and holds the same secrets as the `.enc` copy.


## 1.6.4 bridge: reading the 1.7.0 formats

1.6.4 can READ, but never write, what 1.7.0 will write (full design: `docs/DESIGN-1.7.0.md`), so a
rollback from 1.7.0 to 1.6.4 keeps everything readable:

* `zikomedia/keystore.py`: the key-encryption key (`<ZM_KEYS_DIR>/kek`, 32 bytes, mode 0640 or
  stricter) and `keystore.sqlite3` (per-user data keys, wrapped with the KEK). Default
  `ZM_KEYS_DIR=/etc/ziko-media/keys`, outside the data dir, so no backup contains them. Opened
  read-only and only if present; a half-present or world-readable key store is reported (log +
  `ziko-media status`, exit 1) and nothing encrypted is then served.
* `ZMBLB2` blobs (`blob_crypto.py`, `LocalBackend._read_v2`): per-user key, header authenticated by
  every chunk, last-chunk flag and exact size check (swapped, dropped, truncated or extended data
  fails). Also decrypted before any Telegram re-upload.
* `zmc1:` columns (`column_crypto.py`): `files.name`, `files.tg_file_id`, `audit.detail`,
  `payment_receipts.photo_file_id`/`photo_unique_id`, AAD bound to table, column and row id.
  Decoded in the store's row readers; a missing or destroyed key raises an error, never shows
  ciphertext. Known limit: file-name search and name sorting do not see inside encrypted names.
* Migration 13: empty `jobs`, `deletion_requests` and `key_refs` tables (no key material).


## Backups (1.6.5-c, `zikomedia/backups.py`)

`sudo ziko-media backup` (also the menu, the pre-update backup and the daily timer):

1. one writer at a time (`flock` on `/var/backups/ziko-media/.lock`; a second run is refused);
2. leftovers of a crashed run (`.*.partial`, `.staging-*`) are removed;
3. refuses to start unless the worst case (no compression) leaves 1 GB free;
4. databases as SQLite backup-API snapshots, each `PRAGMA integrity_check`ed (failure = no backup);
   `files/incoming` (half-received uploads) and `bot-api` are never archived;
5. archive written as `.<name>.partial`, fsynced, renamed, plus `<name>.sha256`; it contains
   `.ziko-backup-manifest.json` (sha256 and size of every file, schema of every database) --
   no user file names (blobs are named by content hash) and no secrets of its own;
6. `verify` re-checks the archive alone (whole-file sha256, every member against the manifest,
   no unsafe/extra/missing members, each database opened and integrity-checked, schema not newer
   than this release); an archive that fails is renamed `failed-<name>` and never rotated;
7. only then are regular archives beyond the newest 7 rotated out. `pre-update-*` (3 kept) and
   `*.enc` exports (never deleted automatically) are separate.

`sudo ziko-media backup verify FILE [--json]` is read-only (exit 0 ok, 1 failed, 2 usage).
The outcome of the last run is in `last-backup.json` and shown by `ziko-media status`.
Still true until 1.7.0: every backup contains `bot-tokens.key` and `files-secret.key`.

**Daily timer (1.6.5-c2):** `deploy/ziko-media-backup.timer` runs `ziko-media backup --scheduled`
at 03:30 server time (+ up to 30 min), and after the next boot if that time was missed
(`Persistent=true`). `install.sh` installs it when the code ships it and removes it on a rollback
to code that does not. The outcome is also copied to `<data dir>/backup-status.json` (not archived);
the service's cleanup loop alerts the admins (at most once per 24 h) when the last run failed or
the last verified backup is older than 36 h. `ziko-media status` shows whether the timer exists.
**Updating from 1.6.4:** `ziko-media update` runs the OLD installer, which does not know the timer;
run `sudo bash /opt/ziko-media/install.sh --update` once afterwards (status says so).
