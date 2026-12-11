# AUDIT — ZIKO Media 1.6.2

**Status:** built locally, not yet on GitHub and not deployed. This file ships inside `ziko-media-1.6.2.zip`.
**Replaces:** the 1.6.1 package (`ziko-media-1.6.1.zip`, sha256 `002d8a2c…aef`). That package was never published and **must not be used**: it had the blockers below, plus two truncated lines that crashed the CLI and the bot.
**Base:** `ziko-media-1.6.0-patched.zip` + the 1.6.1 changes (see `AUDIT-ziko-media-1.6.1.md`) + the fixes below.

---

## 1. Blockers fixed

| ID | Problem in 1.6.1 | Fix in 1.6.2 | Files |
|---|---|---|---|
| F-01 | The new `#t=` panel login used an inline `<script>` that the CSP (`default-src 'none'`) blocks, so every login link failed. | There is now one script, served from `/static/app.js`, and the CSP allows it with `script-src 'self'`. The login form starts `hidden` and the script fills in the token and shows the form. With no token, the "incomplete link" message shows instead. A `<noscript>` notice was added. Legacy `?t=` links still work. | `web.py` |
| F-02 | One client could send 3 reports and revoke every link of any file, permanently. | **Reversible hold.** Migration 12 adds `files.held_at`. The threshold now counts **distinct reporters** (`count_pending_reporters`). A held file resolves to the new `held` state: HTTP 403 on the web, `state.held` in Telegram. The links themselves are not changed. In the panel, "▶️ release" lifts the hold and dismisses that file's pending reports. Dismissing reports until fewer than 3 reporters remain also lifts the hold. `revoke_links_for_file` was removed. | `store.py`, `web.py`, `migrations.py`, `delivery.py`, `i18n.py` |
| F-03 | A rollback to 1.6.0 failed because the schema v12 database is newer than 1.6.0 accepts (v11). The 1.6.1 AUDIT wrongly said this was harmless. | (a) `install.sh --rollback` and the automatic rollback after a failed update now call `ensure_db_fits_code`. If the database is newer than the code, it restores `files.sqlite3.pre-v<N>-upgrade.bak` and keeps the newer database aside. (b) The CLI "Rollback" and the new `sudo ziko-media rollback --yes` stop the service, restore the pre-update **data**, put back the recorded commit, then roll back the **code**. The newer code never starts in between. (c) `install.sh` now re-runs itself from a copy in `/tmp`, because `git reset --hard` rewrote the script while bash was reading it. | `install.sh`, `cli.py` |
| F-04 | Ruff F841 at `tests/test_files_web.py:103`. | Fixed. **Note:** the baseline "unused import in `tests/test_master_platform_lang.py`" does not exist in this source tree (every import is used). The GitHub copy of that file is different, and this package replaces it. | tests |
| F-05 | CI did not run on `release/*`. | CI now triggers on `main`, `release/**`, `v*` tags, PRs, manual runs and weekly. `fail-fast: false`. Python 3.14 is added as an experimental job that cannot fail the run. `bash -n` and shellcheck now also cover `publish-and-update.sh`. | `.github/workflows/ci.yml` |

## 2. Regressions found in 1.6.1 itself (new)

| Problem | Effect | Fix |
|---|---|---|
| `cli.py::main()` had the bare line `values` instead of `values = read_env()`. | Every root command (`status`, `update`, `backup`, the menu…) crashed with `NameError`. | Line restored. Test: `test_cli_main_reads_the_env_before_running_a_command`. |
| `bot.py::human_size()` had the bare line `value` instead of `value = float(size)`. | Any message that shows a file size crashed. | Line restored. A whole-tree check for bare-name statements now finds nothing. |
| `sudo ziko-media update` (the command line, not the menu) did not make a pre-update backup. | Rollback had nothing to restore after a CLI update. | It now makes the backup first and aborts if the backup fails. |
| Pre-update backups were never rotated, and each was a second full copy. | The disk filled up after many updates. | Hard link where possible, and only the newest `PRE_UPDATE_KEEP=3` are kept. |

## 3. Other fixes

- **F-10:** the "delete file" confirmation used `onclick`, which the CSP blocks, so files were deleted with no prompt. It is now `<form data-confirm=…>`, handled by `/static/app.js`.
- **F-11b:** the privacy text is now built from the server's real setting (`privacy_text(encrypted=…)`). It also states that comments and activity records are kept. The `/delete_my_data` confirmation now says exactly what is deleted (active files and their links) and what is kept. A full purge is still planned for 1.7.0.
- **F-14:** `publish-and-update.sh` refuses to publish **changed code under an existing tag**. It also refuses when `__init__.py` and `pyproject.toml` versions differ.
- **F-15:** the publish script no longer hard-codes `main`. It uses the current branch, `ZM_BRANCH`, or `main` in a new repo. A freshly extracted folder continues the remote history (`reset --soft origin/<branch>`) instead of being rejected. It runs `sudo ZM_BRANCH=<branch> ziko-media update`, or only pushes when `ZM_SKIP_UPDATE=1` is set, so you can deploy after CI is green.
- **F-16:** the test gate now runs **before the commit**. It uses `ZM_PYTHON`, then `./.venv`, then `/opt/ziko-media/.venv`, then `python3`, whichever has pytest. A failure stops everything. Previously `set -o pipefail` could exit with no message.
- **Encryption at rest is now opt-in:** `ZM_ENCRYPT_BLOBS` defaults to **0** until 1.7.0 (F-08 key placement, F-12 header authentication). An existing `blobs-secret.key` is always loaded **for reading** (`LocalBackend(read_key=…)`), so turning encryption off never strands files that are already encrypted.

## 4. The 6 baseline test failures

| # | Test | Fix |
|---|---|---|
| 1, 4 | `test_upload_shows_no_web_link_when_platform_is_telegram_only`, `test_dedup_reuse_respects_a_lowered_web_limit` | New `FileStore.set_platform_defaults(**kw)` updates the defaults and clears the settings cache. Tests use it instead of editing `store.defaults` directly. |
| 2 | `test_regenerating_a_link_also_respects_telegram_only_mode` | `bot.link_urls` uses the cached `service.telegram_url()` and only falls back to `bot.me()`. That also saves one `getMe` call per link. The test session's `GetMe` now returns a real `User`. |
| 3 | `test_files_above_the_web_limit_stay_in_telegram[too-big-None]` | `FakeBot` raises the real `TelegramBadRequest`. |
| 5 | `test_plan_expiry_falls_back_to_platform_defaults` | Cached settings now expire no later than the plan's `expires_at` (store clock). This is a product fix, not just a test fix. |
| 6 | `test_pre_existing_rows_are_searchable_after_upgrading_from_an_older_schema` | The test asserts `schema_version() == LATEST`. |

## 5. New tests

`test_files_web.py`: hold after distinct reporters, a single client cannot hold a file, release restores all links, dismiss releases, one static script and no inline code, privacy text matches the setting.
`test_files_store_hold.py` (new): hold and release, tenant isolation, distinct-reporter counting.
`test_files_store_settings_cache.py`: `set_platform_defaults` is never stale.
`test_files_backend.py`: encrypted blobs stay readable after encryption is turned off.
`test_cli.py`: rollback order (`stop` → `--rollback`, no start in between) and the commit file is preserved; pre-update rotation; the `main()` line.
`test_project.py`: publish tag guard and branch handling, `ensure_db_fits_code` wiring, installer runs from a copy, CI release trigger, no inline `<script>`/`on*=` in emitted HTML.

## 6. What was and was NOT verified here

**Verified in this environment:**
- Every `.py` file parses.
- Static checks over the whole tree for undefined names, unused imports and locals, bare-name statements and f-strings with no placeholders: clean. One false positive is a class attribute in a test.
- All 12 migrations applied to a real SQLite database. The hold, release, distinct-reporter, dismiss-all and report-list queries were run.
- `_judge` was run for single, held, bundle-with-one-held, deleted and suspended links.
- `/static/app.js` was run in Node against a simulated page: token copied, URL cleaned, missing-token message, confirm accepted or declined.
- The CLI rollback was dry-run on temporary files: rotation kept 3, order was `stop` → `--rollback`, data restored, commit file preserved, and with no recorded commit it fell back to data only plus `start`.

**NOT run here** (this sandbox has no pytest, aiogram or aiosqlite, and cannot run bash): the pytest suite, ruff, shellcheck, `bash -n`, a real install/update/rollback. **GitHub Actions is the gate.** Do not deploy until CI is green.

## 7. Deploy notes and warnings

1. Migration **12** now also adds `files.held_at`. 1.6.1 was never deployed, so editing migration 12 is safe. Do not deploy the old 1.6.1 zip anywhere.
2. Rollback to 1.6.0 after 1.6.2 has run: use `sudo ziko-media rollback --yes`, which restores code and data. Anything done after the update is kept aside in `/var/lib/ziko-media.pre-restore-<time>`, not merged.
3. If you turn on `ZM_ENCRYPT_BLOBS=1`, you **cannot roll back to 1.6.0** (it cannot read encrypted files). Keep it off in 1.6.x.
4. Manual card payment stays **off** unless `ZM_ENABLE_MANUAL_PAYMENT=1` is set, together with the card number and holder.
5. New CLI command: `sudo ziko-media rollback --yes`. CLI `update` now makes a pre-update backup first.

## 8. Deferred to 1.7.0

F-08 key out of the data dir/backups (KEK/DEK), then encryption on by default · F-12 `ZMBLB2` with authenticated header and length · F-09 double-submit CSRF · F-11 full user-data purge · F-17 security headers on streamed downloads · F-18 album grouping · F-21 bundle reports attributed per file · batched deletes · per-tenant upload fairness and a persistent job queue.

## 9. Changed files (vs the 1.6.1 package)

`zikomedia/`: `__init__.py`, `web.py`, `store.py`, `migrations.py`, `cli.py`, `bot.py`, `delivery.py`, `i18n.py`, `config.py`, `service.py`, `backend.py`
Root/scripts/CI: `install.sh`, `scripts/publish-and-update.sh`, `.github/workflows/ci.yml`, `pyproject.toml`, `README.md`, `docs/ARCHITECTURE.md`
Tests: `conftest.py`, `files_helpers.py`, `test_files_web.py`, `test_files_bot.py`, `test_files_ingest.py`, `test_files_store_search.py`, `test_files_store_settings_cache.py`, `test_files_backend.py`, `test_files_config.py`, `test_cli.py`, `test_project.py`, new `test_files_store_hold.py`
