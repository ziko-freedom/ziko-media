# ZIKO Media architecture

* `zikomedia/main.py` — master bot process: registry, child manager, files controller, dispatcher.
* `zikomedia/master.py` — master menu, step-by-step child bot connection (token validated with
  `getMe`, message deleted, token Fernet-encrypted), per-owner bot management.
* `zikomedia/runner.py` + `child.py` — one long-polling task and dispatcher per child bot,
  restart with backoff, disabled automatically when Telegram rejects the token.
* `zikomedia/registry.py` — `bots.sqlite3`; a bot belongs to exactly one owner.
* Files service (tenant 0 = master bot, tenant N = child bot ID):
  `config`, `runtime_config` (values chosen in `/files_setup`), `migrations` (`files.sqlite3`,
  `PRAGMA user_version`), `store` (`TenantFiles` binds every query to one tenant), `backend`
  (content-addressed local storage, streamed + atomic writes), `ingest` (Telegram -> storage),
  `bot` (upload/`/files`/`/panel`), `web` (download pages with Range + web panel), `service`
  (live start/stop, cleanup loop), `setup_panel` (wizard in the master bot).

Telegram `file_id`s are never treated as storage: `getFile` links expire and the public Bot API
serves at most 20 MB, so every file is copied once into permanent storage.
