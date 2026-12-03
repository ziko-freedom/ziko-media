#!/usr/bin/env bash
# ZIKO Media -- publish to GitHub, then update the running service (if any).
#
# This is the ONE file for the whole git+update routine on the Ubuntu server:
#   1. Commits and tags the current source tree with its own version
#      (read automatically from zikomedia/__init__.py -- never typed by hand).
#   2. Pushes to GitHub FIRST (main branch + the version tag). Nothing below
#      this step runs if the push fails.
#   3. Only after a successful push: if the ziko-media systemd service is
#      installed and running on THIS machine, runs its own update command
#      (`sudo ziko-media update`), which pulls the exact commit just pushed
#      and restarts the service. Nothing here duplicates that logic --
#      it is the existing /opt/ziko-media/install.sh --update path.
#
# Usage (run once from inside the extracted project folder, i.e. the folder
# that contains this script, `zikomedia/`, `pyproject.toml`, etc.):
#
#   ./scripts/publish-and-update.sh                  # remote already configured
#   ./scripts/publish-and-update.sh <github-repo-url>  # first time only
#
# Safe to re-run: skips the commit/tag if there is nothing new, and skips the
# service update step entirely if no ziko-media service is running here.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."  # project root, regardless of cwd

VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' zikomedia/__init__.py)"
[[ -n "$VERSION" ]] || { echo "error: could not read version from zikomedia/__init__.py" >&2; exit 1; }
TAG="v$VERSION"

echo "==> ZIKO Media $VERSION"

# --- 1. git repo + remote -----------------------------------------------
if [[ ! -d .git ]]; then
  echo "==> No git repo here yet -- initializing"
  git init -q
  git branch -M main
fi

if ! git remote get-url origin >/dev/null 2>&1; then
  if [[ -n "${1:-}" ]]; then
    git remote add origin "$1"
    echo "==> origin set to $1"
  else
    echo "error: no 'origin' remote configured yet." >&2
    echo "       run once with the GitHub repo URL as the argument:" >&2
    echo "       ./scripts/publish-and-update.sh https://github.com/<user>/<repo>.git" >&2
    exit 1
  fi
fi

# --- 2. commit + tag (skipped cleanly if nothing changed) --------------
git add -A
if git diff --cached --quiet; then
  echo "==> no source changes to commit"
else
  git commit -q -m "ZIKO Media $VERSION"
  echo "==> committed"
fi

if git rev-parse "$TAG" >/dev/null 2>&1; then
  echo "==> tag $TAG already exists, not re-tagging"
else
  git tag "$TAG"
  echo "==> tagged $TAG"
fi

# --- 3. push to GitHub FIRST -- everything below depends on this succeeding
git push -u origin main
git push origin "$TAG"
echo "==> pushed $TAG to GitHub"

# --- 4. update the running service, only via its own CLI ----------------
if ! systemctl is-active --quiet ziko-media 2>/dev/null; then
  echo "==> no running ziko-media service on this machine -- nothing to update here"
  exit 0
fi

if [[ -d /opt/ziko-media/.git ]]; then
  echo "==> ziko-media service is running here -- updating it via its own CLI"
  sudo ziko-media update
else
  echo "==> ziko-media service is running, but /opt/ziko-media is not a git checkout yet."
  echo "    'sudo ziko-media update' needs it to be one. One-time fix:"
  echo "      sudo ZM_REPO=\"$(git remote get-url origin)\" bash install.sh --update"
fi
