#!/usr/bin/env bash
# ZIKO Media -- publish to GitHub, then update the running service (if any).
#
# This is the ONE file for the whole git+update routine on the Ubuntu server:
#   1. Runs this project's own tests (if pytest is available) BEFORE anything is committed.
#      Override with ZM_SKIP_TESTS=1. GitHub Actions (.github/workflows/ci.yml) runs the full
#      suite again on every push either way.
#   2. Commits and tags the current source tree with its own version (read automatically from
#      zikomedia/__init__.py -- never typed by hand). Refuses to stage an obviously sensitive file
#      (.env, *.key, *.pem; override with ZM_ALLOW_SENSITIVE_COMMIT=1), and refuses to publish
#      changed code under a version tag that already exists (bump the version first: the server
#      only ever updates to a NEW vX.Y.Z tag, so such a commit would never be deployed).
#   3. Pushes to GitHub FIRST (the branch + the version tag). Nothing below runs if that fails.
#   4. Only after a successful push: if the ziko-media service is running on THIS machine,
#      updates it with its own CLI (`sudo ziko-media update`), which makes a pre-update backup,
#      checks out the tag just pushed and restarts the service.
#
# Usage (run from inside the extracted project folder):
#
#   ./scripts/publish-and-update.sh                     # remote already configured
#   ./scripts/publish-and-update.sh <github-repo-url>   # first time only
#
# Env: ZM_BRANCH (branch to publish to; default: the current branch, or main in a new repo),
#      ZM_PYTHON (interpreter for the test gate), ZM_SKIP_TESTS=1, ZM_ALLOW_SENSITIVE_COMMIT=1,
#      ZM_SKIP_UPDATE=1 (push only; update later, after GitHub Actions is green).
# Safe to re-run: skips the commit/tag if there is nothing new.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."  # project root, regardless of cwd

die() { echo "error: $*" >&2; exit 1; }

VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' zikomedia/__init__.py)"
[[ -n "$VERSION" ]] || die "could not read version from zikomedia/__init__.py"
PYPROJECT_VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -n 1)"
[[ "$PYPROJECT_VERSION" == "$VERSION" ]] \
  || die "version mismatch: zikomedia/__init__.py says $VERSION, pyproject.toml says ${PYPROJECT_VERSION:-nothing}"
TAG="v$VERSION"
echo "==> ZIKO Media $VERSION"

# --- 1. test gate, on the working tree, before anything is committed ----------
pick_python() {
  local p
  for p in "${ZM_PYTHON:-}" ./.venv/bin/python /opt/ziko-media/.venv/bin/python python3; do
    [[ -n "$p" ]] || continue
    if command -v "$p" >/dev/null 2>&1 && "$p" -m pytest --version >/dev/null 2>&1; then
      printf '%s' "$p"
      return 0
    fi
  done
  return 1
}
if [[ "${ZM_SKIP_TESTS:-0}" != "1" && -d tests ]]; then
  if py="$(pick_python)"; then
    echo "==> tests ($py -m pytest; ZM_SKIP_TESTS=1 to bypass)"
    log="$(mktemp)"
    if ! "$py" -m pytest -q -p no:cacheprovider >"$log" 2>&1; then
      tail -n 20 "$log"
      rm -f "$log"
      die "tests failed; nothing was committed or pushed"
    fi
    tail -n 1 "$log"
    rm -f "$log"
  else
    echo "==> no interpreter with pytest here -- test gate skipped (GitHub Actions still runs it)"
  fi
fi

# --- 2. git repo + remote ---------------------------------------------------
if [[ ! -d .git ]]; then
  echo "==> no git repo here yet -- initializing"
  git init -q
fi
if ! git remote get-url origin >/dev/null 2>&1; then
  [[ -n "${1:-}" ]] || die "no 'origin' remote yet; run once as: ./scripts/publish-and-update.sh https://github.com/<user>/<repo>.git"
  git remote add origin "$1"
  echo "==> origin set to $1"
fi
CURRENT="$(git symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
if git rev-parse -q --verify HEAD >/dev/null; then
  BRANCH="${ZM_BRANCH:-$CURRENT}"
else
  BRANCH="${ZM_BRANCH:-main}"
  git symbolic-ref HEAD "refs/heads/$BRANCH"  # no commit yet: just name the first branch
  CURRENT="$BRANCH"
fi
[[ -n "$BRANCH" ]] || die "detached HEAD; git checkout a branch first, or set ZM_BRANCH"
if [[ "$CURRENT" != "$BRANCH" ]]; then
  die "on branch '${CURRENT:-detached HEAD}', but publishing to '$BRANCH'; git checkout $BRANCH first (or unset ZM_BRANCH)"
fi

# The remote may already have history (repo created elsewhere, or this is a freshly extracted
# zip in a new folder): build on top of it instead of a push that gets rejected as unrelated.
git fetch -q --tags origin 2>/dev/null || true
if ! git rev-parse -q --verify HEAD >/dev/null && git rev-parse -q --verify "origin/$BRANCH" >/dev/null; then
  git reset -q --soft "origin/$BRANCH"
  echo "==> continuing the existing history of origin/$BRANCH"
fi

# --- 3. commit + tag ----------------------------------------------------------
git add -A
sensitive="$(git diff --cached --name-only | grep -E '(^|/)(\.env(\..*)?|.*\.key|.*\.pem)$' || true)"
if [[ -n "$sensitive" && "${ZM_ALLOW_SENSITIVE_COMMIT:-0}" != "1" ]]; then
  echo "error: refusing to commit what looks like a secret file:" >&2
  echo "$sensitive" | sed 's/^/    /' >&2
  echo "       if this is intentional, rerun with ZM_ALLOW_SENSITIVE_COMMIT=1" >&2
  git reset -q  # unstage everything added above; nothing has been committed
  exit 1
fi
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  tagged="$(git rev-parse "$TAG^{commit}")"
  if ! git diff --cached --quiet "$tagged" --; then
    git reset -q
    die "$TAG already exists for different code; bump the version (zikomedia/__init__.py + pyproject.toml) first -- the server only updates to a NEW tag"
  fi
fi
if git diff --cached --quiet; then
  echo "==> no source changes to commit"
else
  git commit -q -m "ZIKO Media $VERSION"
  echo "==> committed $(git rev-parse --short HEAD)"
fi
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  echo "==> tag $TAG already exists (same code), not re-tagging"
elif git config --get user.signingkey >/dev/null 2>&1; then
  git tag -s "$TAG" -m "ZIKO Media $VERSION"
  echo "==> tagged and GPG-signed $TAG"
else
  git tag -a "$TAG" -m "ZIKO Media $VERSION"
  echo "==> tagged $TAG (unsigned -- set git config user.signingkey to sign future tags)"
fi

# --- 4. push to GitHub FIRST -- everything below depends on this succeeding ----
git push -q -u origin "$BRANCH"
git push -q origin "$TAG"
echo "==> pushed $BRANCH + $TAG to GitHub"

# --- 5. update the running service, only via its own CLI ----------------------
if [[ "${ZM_SKIP_UPDATE:-0}" == "1" ]]; then
  echo "==> ZM_SKIP_UPDATE=1: not updating; once GitHub Actions is green run: sudo ziko-media update"
  exit 0
fi
if ! systemctl is-active --quiet ziko-media 2>/dev/null; then
  echo "==> no running ziko-media service on this machine -- nothing to update here"
  exit 0
fi
if [[ ! -d /opt/ziko-media/.git ]]; then
  echo "==> ziko-media is running, but /opt/ziko-media is not a git checkout yet. One-time fix:"
  echo "      sudo ZM_REPO=\"$(git remote get-url origin)\" ZM_BRANCH=$BRANCH bash install.sh --update"
  exit 0
fi
echo "==> updating the running service via its own CLI (branch $BRANCH)"
sudo ZM_BRANCH="$BRANCH" ziko-media update
