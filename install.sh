#!/usr/bin/env bash
# ZIKO Media installer and updater (safe to run again; keeps settings and data).
#   curl -fsSL https://raw.githubusercontent.com/ziko-freedom/ziko-media/main/install.sh | sudo bash
# Options: --update (non-interactive, keep settings), --rollback (code back to before the last
#   --update; the database schema is brought back with it). Env: ZM_REPO, ZM_BRANCH,
#   ZM_REQUIRE_SIGNED_TAG=1 (abort an update/first-install instead of falling back to an
#   unverified branch tip when no GPG-signed vX.Y.Z release tag is found -- see
#   resolve_update_target() below). This installer itself is still fetched over the pipe above
#   like any curl|bash installer; THAT download is not signature-checked by anything in this
#   file (there is nothing yet to check it against before this script has even run) -- review it
#   before piping to `sudo bash` if that first download is part of your threat model. What this
#   file DOES verify, every time it updates existing code with --update, is covered below.
# Separate from ZIKO: own user, service, directories and port; other installations are not touched.
set -euo pipefail

REPO="${ZM_REPO:-https://github.com/ziko-freedom/ziko-media.git}"
BRANCH="${ZM_BRANCH:-main}"
APP_DIR=/opt/ziko-media
CONF_DIR=/etc/ziko-media
ENV_FILE=/etc/ziko-media/ziko-media.env
DATA_DIR=/var/lib/ziko-media
APP_USER=ziko-media
SERVICE=ziko-media
UPDATE=0
[[ "${1:-}" == "--update" ]] && UPDATE=1
ROLLBACK=0
[[ "${1:-}" == "--rollback" ]] && ROLLBACK=1

c() { printf '\033[%sm%s\033[0m\n' "$1" "$2"; }
step() { c "1;36" "==> $*"; }
ok() { c 32 "    $*"; }
die() { c 31 "error: $*" >&2; exit 1; }

# Run from a private copy (1.6.2): the `git reset --hard` below rewrites THIS file inside
# $APP_DIR while bash is still reading it -- bash reads a script as it goes, so the rest of an
# update/rollback could otherwise run a mix of old and new lines. Not needed for curl | bash.
if [[ -z "${ZM_INSTALL_COPY:-}" && -f "${BASH_SOURCE[0]:-}" ]]; then
  ZM_INSTALL_COPY="$(mktemp /tmp/ziko-media-install.XXXXXX)"
  cp "${BASH_SOURCE[0]}" "$ZM_INSTALL_COPY"
  export ZM_INSTALL_COPY
  exec bash "$ZM_INSTALL_COPY" "$@"
fi
if [[ -n "${ZM_INSTALL_COPY:-}" ]]; then
  trap 'rm -f "$ZM_INSTALL_COPY"' EXIT
fi

# S5 hardening (1.6.1): before, "install.sh --update" did a blind
# `git fetch` + `git reset --hard origin/$BRANCH` -- whatever the floating branch tip was at
# that moment, trusted completely, with no signature or version check. This resolves an actual
# RELEASE instead: the newest `vX.Y.Z` tag reachable from origin/$BRANCH (the same tags
# scripts/publish-and-update.sh creates), and verifies its GPG signature when one exists.
#
# Runs inside a subshell (command substitution) -- callers MUST check its exit status
# (`target="$(resolve_update_target ...)" || die "..."`), not just use the printed value, because
# a `die`/`exit` inside this function only terminates that subshell, not the whole script.
resolve_update_target() {
  local dir="$1" branch="$2"
  git -C "$dir" fetch --quiet --tags origin "$branch" >&2
  local latest_tag
  latest_tag="$(git -C "$dir" tag --list 'v*' --merged "origin/$branch" --sort=-v:refname 2>/dev/null | head -n1 || true)"
  if [[ -z "$latest_tag" ]]; then
    c 33 "    no version tag (v*) found on origin/$branch -- using the branch tip directly, unverified" >&2
    if [[ "${ZM_REQUIRE_SIGNED_TAG:-0}" -eq 1 ]]; then
      die "ZM_REQUIRE_SIGNED_TAG=1 but no tag was found on origin/$branch"
    fi
    printf '%s' "origin/$branch"
    return 0
  fi
  if git -C "$dir" verify-tag "$latest_tag" >/dev/null 2>&1; then
    ok "tag $latest_tag has a valid, trusted GPG signature" >&2
  else
    c 33 "    tag $latest_tag exists but is NOT verifiably GPG-signed (unsigned, or no trusted key configured here)" >&2
    if [[ "${ZM_REQUIRE_SIGNED_TAG:-0}" -eq 1 ]]; then
      die "ZM_REQUIRE_SIGNED_TAG=1 but $latest_tag is not verifiably signed"
    fi
  fi
  printf '%s' "$latest_tag"
}

[[ $EUID -eq 0 ]] || die "run as root: curl -fsSL .../install.sh | sudo bash"

# --rollback: a separate, minimal path back to the code version recorded by the LAST --update
# (see PRE_UPDATE_COMMIT_FILE below). Keeps settings and files; moves the code back, reinstalls
# dependencies for that commit, brings the database schema back if the newer release migrated it
# (ensure_db_fits_code), then restarts the service.
PRE_UPDATE_COMMIT_FILE="$DATA_DIR/pre-update-commit.txt"

# After the CODE moved back, the database may carry a newer schema than that code knows, and
# store.py then refuses to start ("schema vN is newer than this release") -- finding F-03 of
# the 1.6.1 audit. Put back the snapshot the newer release wrote just before it migrated
# (store.py::_snapshot_before_migration, files.sqlite3.pre-v<OLD>-upgrade.bak) and keep the
# newer database aside. Changes made after that upgrade are NOT in the snapshot: restore a
# backup instead if they matter (`sudo ziko-media rollback --yes` restores code + data together).
ensure_db_fits_code() {
  local db="$DATA_DIR/files.sqlite3" py="$APP_DIR/.venv/bin/python" code_v db_v snap keep f stamp
  [[ -f "$db" ]] || return 0
  code_v="$(cd "$APP_DIR" && "$py" -c 'from zikomedia.migrations import LATEST; print(LATEST)')" \
    || die "could not read the schema version of the rolled-back code"
  db_v="$("$py" -c 'import sqlite3, sys; c = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True); print(c.execute("PRAGMA user_version").fetchone()[0])' "$db")" \
    || die "could not read the schema version of $db"
  if (( db_v <= code_v )); then
    return 0
  fi
  snap="$db.pre-v${code_v}-upgrade.bak"
  [[ -f "$snap" ]] || die "database schema v$db_v is newer than this code (v$code_v) and $snap does not exist; restore a pre-update backup: sudo ziko-media rollback --yes"
  step "Database schema v$db_v -> v$code_v"
  systemctl stop "$SERVICE" 2>/dev/null || true
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  keep="$db.v${db_v}-rolled-back-$stamp"
  for f in "$db" "$db-wal" "$db-shm"; do
    if [[ -e "$f" ]]; then mv "$f" "$keep${f#"$db"}"; fi
  done
  cp -p "$snap" "$db"
  # Used up: the next upgrade must write a fresh snapshot, not find this stale one.
  mv "$snap" "$snap.used-$stamp"
  chown "$APP_USER:$APP_USER" "$db"
  chmod 600 "$db"
  c 33 "    restored the v$code_v snapshot; the newer database is kept at $keep"
}

# Daily verified backup (1.6.5-c2). Installed when the checked-out code ships the units, and
# REMOVED when it does not (a rollback to <= 1.6.4, whose CLI has no `backup --scheduled`).
sync_backup_timer() {
  if [[ -f "$APP_DIR/deploy/ziko-media-backup.timer" ]]; then
    install -d -m 700 /var/backups/ziko-media
    install -m 644 "$APP_DIR/deploy/ziko-media-backup.service" /etc/systemd/system/ziko-media-backup.service
    install -m 644 "$APP_DIR/deploy/ziko-media-backup.timer" /etc/systemd/system/ziko-media-backup.timer
    systemctl daemon-reload
    systemctl enable --quiet --now ziko-media-backup.timer
    ok "daily backup timer enabled (systemctl list-timers ziko-media-backup.timer)"
  elif [[ -f /etc/systemd/system/ziko-media-backup.timer ]]; then
    systemctl disable --quiet --now ziko-media-backup.timer 2>/dev/null || true
    rm -f /etc/systemd/system/ziko-media-backup.timer /etc/systemd/system/ziko-media-backup.service
    systemctl daemon-reload
    c 33 "    removed the daily backup timer (this code version does not support it)"
  fi
}

if [[ "$ROLLBACK" -eq 1 ]]; then
  [[ -f "$PRE_UPDATE_COMMIT_FILE" ]] || die "no pre-update commit was recorded (run --update at least once first)"
  [[ -d "$APP_DIR/.git" ]] || die "$APP_DIR is not a git checkout; cannot roll back"
  target_sha="$(cat "$PRE_UPDATE_COMMIT_FILE")"
  step "Rolling back code to $target_sha"
  git -C "$APP_DIR" reset --quiet --hard "$target_sha"
  chmod -R go-w "$APP_DIR"
  ok "version $(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$APP_DIR/zikomedia/__init__.py"), commit $(git -C "$APP_DIR" rev-parse --short HEAD)"
  step "Python environment"
  "$APP_DIR/.venv/bin/python" -m pip install --disable-pip-version-check -q --upgrade -r "$APP_DIR/requirements.txt"
  ok "dependencies installed"
  ensure_db_fits_code
  sync_backup_timer
  step "Service"
  systemctl restart "$SERVICE"
  sleep 4
  if systemctl is-active --quiet "$SERVICE"; then
    ok "rolled back to $target_sha and running"
  else
    journalctl -u "$SERVICE" -n 30 --no-pager || true
    die "the service did not start after rollback (log above); the data directory was not touched"
  fi
  exit 0
fi
TTY=/dev/tty
if [[ "$UPDATE" -eq 0 && ! -r "$TTY" ]]; then
  die "an interactive terminal is required (or use --update on an existing installation)"
fi
ask() { local v; read -r -p "$1" v <"$TTY"; printf '%s' "$v"; }
ask_secret() { local v; read -r -s -p "$1" v <"$TTY"; printf '\n' >"$TTY"; printf '%s' "$v"; }
yes_default() { local a; a="$(ask "$1 [Y/n] ")"; [[ -z "$a" || "$a" =~ ^[Yy] ]]; }
# Bot API call; the token goes to curl through a config on stdin, never on the command line.
tg() { printf 'url = "https://api.telegram.org/bot%s/%s"\n' "$1" "$2" | curl -sS --max-time 20 -K -; }
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

c 1 "ZIKO Media installer"
step "Prerequisites"
. /etc/os-release 2>/dev/null || true
[[ "${ID:-}" == "ubuntu" ]] || c 33 "    warning: tested on Ubuntu 24.04 (found ${PRETTY_NAME:-unknown})"
missing=()
for pkg in git curl ca-certificates python3.12 python3.12-venv; do
  dpkg -s "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
done
if ((${#missing[@]})); then
  apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}"
fi
ok "python $(python3.12 -c 'import sys; print(sys.version.split()[0])'), git $(git --version | cut -d' ' -f3)"

step "Service user and directories"
id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$APP_USER"
install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$DATA_DIR"
install -d -m 750 -o root -g "$APP_USER" "$CONF_DIR"
ok "user $APP_USER, data $DATA_DIR, config $CONF_DIR"

step "Code -> $APP_DIR ($BRANCH)"
if [[ -d "$APP_DIR/.git" ]]; then
  if [[ "$UPDATE" -eq 1 ]]; then
    # So "install.sh --rollback" has something to go back to if THIS update turns out bad.
    git -C "$APP_DIR" rev-parse HEAD >"$PRE_UPDATE_COMMIT_FILE"
  fi
  update_target="$(resolve_update_target "$APP_DIR" "$BRANCH")" \
    || die "update aborted (see the message above); nothing on this server was changed"
  git -C "$APP_DIR" reset --quiet --hard "$update_target"
elif [[ -e "$APP_DIR" ]]; then
  die "$APP_DIR exists but is not a ZIKO Media checkout; move it away first"
else
  git clone --quiet --branch "$BRANCH" "$REPO" "$APP_DIR"
  # Same tag resolution/signature check as an update, applied to the very first checkout too --
  # first install is the single most security-sensitive moment to trust an unverified branch tip.
  update_target="$(resolve_update_target "$APP_DIR" "$BRANCH")" \
    || die "install aborted (see the message above); $APP_DIR was cloned but nothing else ran"
  git -C "$APP_DIR" reset --quiet --hard "$update_target"
fi
chmod -R go-w "$APP_DIR"
ok "version $(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$APP_DIR/zikomedia/__init__.py"), commit $(git -C "$APP_DIR" rev-parse --short HEAD)"

step "Configuration"
configure=1
if [[ -f "$ENV_FILE" ]]; then
  if [[ "$UPDATE" -eq 1 ]] || yes_default "Keep the existing configuration ($ENV_FILE)?"; then
    configure=0
    ok "kept $ENV_FILE"
  fi
elif [[ "$UPDATE" -eq 1 ]]; then
  die "no configuration yet; run the installer without --update first"
fi
if [[ "$configure" -eq 1 ]]; then
  echo "Step 1/2 - master bot token"
  echo "  Create a NEW bot in @BotFather (/newbot). Do not reuse the token of another bot."
  while :; do
    token="$(ask_secret "  Paste the token (hidden): ")"
    if [[ ! "$token" =~ ^[0-9]{5,15}:[A-Za-z0-9_-]{30,64}$ ]]; then
      c 33 "  That does not look like a BotFather token; try again."; continue
    fi
    me="$(tg "$token" getMe || true)"
    if [[ "$(printf '%s' "$me" | json "d.get('ok')" 2>/dev/null)" == "True" ]]; then
      bot_name="$(printf '%s' "$me" | json "d['result']['username']")"
      ok "token accepted: @$bot_name"
      break
    fi
    c 33 "  Telegram rejected this token; check it in @BotFather and try again."
  done
  echo "Step 2/2 - platform admin"
  echo "  Open https://t.me/$bot_name in Telegram, press Start, then press Enter here."
  admin_id=""
  while [[ -z "$admin_id" ]]; do
    ask "  Press Enter after sending /start ... " >/dev/null
    found="$(tg "$token" getUpdates | json "', '.join(sorted({str(u['message']['from']['id']) + ' ' + u['message']['from'].get('first_name','') for u in d.get('result',[]) if 'message' in u}))" 2>/dev/null || true)"
    if [[ -z "$found" ]]; then
      c 33 "  No message received yet. Send /start to @$bot_name and press Enter again,"
      manual="$(ask "  or type your numeric Telegram ID now: ")"
      [[ "$manual" =~ ^[0-9]{3,15}$ ]] && admin_id="$manual"
      continue
    fi
    candidate="${found%% *}"
    if [[ "$found" == *", "* ]]; then
      echo "  Several senders: $found"
      manual="$(ask "  Type the numeric ID of the admin: ")"
      [[ "$manual" =~ ^[0-9]{3,15}$ ]] && admin_id="$manual"
    elif yes_default "  Use $found as platform admin?"; then
      admin_id="$candidate"
    fi
  done
  tmp="$(mktemp "$CONF_DIR/.env.XXXXXX")"
  printf '# ZIKO Media settings (written by install.sh). Files settings are set in the bot: /files_setup\nZM_BOT_TOKEN=%s\nZM_ADMIN_IDS=%s\nZM_DATA_DIR=%s\nZM_LOG_LEVEL=INFO\nZM_MAX_BOTS_PER_USER=1\n' \
    "$token" "$admin_id" "$DATA_DIR" >"$tmp"
  unset token
  chown root:"$APP_USER" "$tmp" && chmod 640 "$tmp" && mv -f "$tmp" "$ENV_FILE"
  ok "saved $ENV_FILE (admin $admin_id)"
fi

step "Python environment"
[[ -x "$APP_DIR/.venv/bin/python" ]] || python3.12 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install --disable-pip-version-check -q --upgrade pip
# --upgrade: an update must also move already-installed dependencies forward (security fixes),
# not just add ones that are missing.
"$APP_DIR/.venv/bin/python" -m pip install --disable-pip-version-check -q --upgrade -r "$APP_DIR/requirements.txt"
ok "dependencies installed"

step "Service"
install -m 644 "$APP_DIR/deploy/ziko-media.service" /etc/systemd/system/ziko-media.service
sync_backup_timer
printf '#!/usr/bin/env bash\ncd %s && exec %s/.venv/bin/python -m zikomedia.cli "$@"\n' "$APP_DIR" "$APP_DIR" \
  >/usr/local/bin/ziko-media
chmod 755 /usr/local/bin/ziko-media
systemctl daemon-reload
systemctl enable --quiet "$SERVICE"
systemctl restart "$SERVICE"
sleep 4
if systemctl is-active --quiet "$SERVICE"; then
  ok "ziko-media is running"
elif [[ "$UPDATE" -eq 1 && -f "$PRE_UPDATE_COMMIT_FILE" ]]; then
  # This update made the service unable to start: automatically undo it rather than leaving a
  # dead service for someone to notice later. Settings and data are never touched by this.
  journalctl -u "$SERVICE" -n 30 --no-pager || true
  c 33 "    the updated service did not start; rolling back the code automatically"
  rollback_sha="$(cat "$PRE_UPDATE_COMMIT_FILE")"
  git -C "$APP_DIR" reset --quiet --hard "$rollback_sha"
  chmod -R go-w "$APP_DIR"
  "$APP_DIR/.venv/bin/python" -m pip install --disable-pip-version-check -q --upgrade -r "$APP_DIR/requirements.txt"
  # The failed release may already have migrated the database before it crashed.
  ensure_db_fits_code
  sync_backup_timer
  systemctl restart "$SERVICE"
  sleep 4
  if systemctl is-active --quiet "$SERVICE"; then
    die "the update failed to start; automatically rolled back to $rollback_sha, which is running again"
  else
    journalctl -u "$SERVICE" -n 30 --no-pager || true
    die "the update failed to start, AND the automatic rollback to $rollback_sha also did not start; check the log above"
  fi
else
  journalctl -u "$SERVICE" -n 30 --no-pager || true
  die "the service did not start (log above)"
fi

c 32 "ZIKO Media is installed."
cat <<EOF
  Next, in Telegram:
    1. Open the master bot and send /start
    2. Tap the files settings button and follow the step-by-step setup
  On the server, open the management panel (menus, no commands to remember):
    sudo ziko-media
EOF
