#!/usr/bin/env bash
# ZIKO Media installer and updater (safe to run again; keeps settings and data).
#   curl -fsSL https://raw.githubusercontent.com/ziko-freedom/ziko-media/main/install.sh | sudo bash
# Options: --update (non-interactive, keep settings). Env: ZM_REPO, ZM_BRANCH.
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

[[ $EUID -eq 0 ]] || die "run as root: curl -fsSL .../install.sh | sudo bash"

# --rollback: a separate, minimal path back to the code version recorded by the LAST --update
# (see PRE_UPDATE_COMMIT_FILE below). Keeps settings and data untouched; only moves the code and
# reinstalls dependencies for that commit, then restarts the service.
PRE_UPDATE_COMMIT_FILE="$DATA_DIR/pre-update-commit.txt"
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
  git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
  git -C "$APP_DIR" reset --quiet --hard "origin/$BRANCH"
elif [[ -e "$APP_DIR" ]]; then
  die "$APP_DIR exists but is not a ZIKO Media checkout; move it away first"
else
  git clone --quiet --branch "$BRANCH" "$REPO" "$APP_DIR"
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
