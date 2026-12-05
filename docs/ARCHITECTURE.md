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
  `PRAGMA user_version`, 11 versions), `store` (`TenantFiles` binds every query to one tenant;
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
the file; a human reviews it in `setup_panel.py`'s pending-reports screen. Rate-limited per-link and
per-client to deter abuse.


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
with `cryptography` installed (`pip install cryptography`) and the private key you saved saved as
`backup-private-key.pem`:

```python
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import struct

blob = open("ziko-media-...tar.gz.enc", "rb").read()
assert blob[:5] == b"ZMBK1"
key_len, = struct.unpack(">H", blob[5:7])
wrapped_key, nonce, ciphertext = blob[7:7+key_len], blob[7+key_len:7+key_len+12], blob[7+key_len+12:]
private_key = serialization.load_pem_private_key(open("backup-private-key.pem", "rb").read(), password=None)
aes_key = private_key.decrypt(wrapped_key, padding.OAEP(
    mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
data = AESGCM(aes_key).decrypt(nonce, ciphertext, None)
open("ziko-media-decrypted.tar.gz", "wb").write(data)
```
