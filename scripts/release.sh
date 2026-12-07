#!/usr/bin/env bash
# Release claude-watch: bump __version__, test, tag, push, GitHub release, update the Homebrew tap.
# Usage: scripts/release.sh X.Y.Z [--dry-run]   (see RELEASING.md)
# --dry-run runs the read-only checks and the tests, and prints every step that would change anything.
set -euo pipefail

usage() {
  echo "usage: $0 X.Y.Z [--dry-run]" >&2
  exit 2
}

VERSION=""
DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h | --help) usage ;;
    -*) usage ;;
    *) [[ -z "$VERSION" ]] || usage; VERSION="$arg" ;;
  esac
done
[[ -n "$VERSION" ]] || usage

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TAP_DIR="${TAP_DIR:-$REPO_DIR/../homebrew-tap}"
INIT="src/claude_watch/__init__.py"
TAG="v$VERSION"
FORMULA="Formula/claude-watch.rb"
cd "$REPO_DIR"

die() {
  echo "error: $*" >&2
  exit 1
}

# Print the step when dry-running, otherwise run it.
run() {
  if ((DRY_RUN)); then
    printf 'DRY-RUN would run:'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

# --- Read-only checks ---------------------------------------------------------------------------
[[ "$VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || die "version '$VERSION' is not X.Y.Z semver"

CURRENT="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$INIT")"
[[ -n "$CURRENT" ]] || die "cannot read __version__ from $INIT"
# sort -V puts the larger version last; equal or smaller means not an increase.
if [[ "$CURRENT" == "$VERSION" || "$(printf '%s\n%s\n' "$CURRENT" "$VERSION" | sort -V | tail -n1)" != "$VERSION" ]]; then
  die "version $VERSION is not greater than current $CURRENT"
fi

[[ "$(git rev-parse --abbrev-ref HEAD)" == "main" ]] || die "not on main"
[[ -z "$(git status --porcelain)" ]] || die "working tree is not clean"
timeout 60 git fetch origin main --tags
[[ "$(git rev-parse HEAD)" == "$(git rev-parse origin/main)" ]] || die "main is not identical to origin/main (pull or push first)"
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then die "tag $TAG already exists"; fi
[[ -d "$TAP_DIR/.git" ]] || die "tap clone not found at $TAP_DIR (set TAP_DIR)"
[[ -z "$(git -C "$TAP_DIR" status --porcelain)" ]] || die "tap working tree is not clean"
command -v gh >/dev/null || die "gh is required"
command -v uvx >/dev/null || die "uvx is required"
echo "Releasing $CURRENT -> $VERSION ($TAG), tap at $TAP_DIR"

# --- Bump, test, lint ---------------------------------------------------------------------------
if ((DRY_RUN)); then
  echo "DRY-RUN would set __version__ = \"$VERSION\" in $INIT"
else
  sed "s/^__version__ = \".*\"$/__version__ = \"$VERSION\"/" "$INIT" >"$INIT.tmp" && mv "$INIT.tmp" "$INIT"
fi
PYTHONPATH=src python3 -m unittest discover -s tests -t .
uvx ruff check src tests
uvx ruff format --check src tests

# --- Commit, tag, push --------------------------------------------------------------------------
run git add "$INIT"
run git commit -m "release: $TAG"
run git tag -a "$TAG" -m "claude-watch $VERSION"
run timeout 60 git push origin main "$TAG"

# --- Wait for CI on the release commit ----------------------------------------------------------
if ((DRY_RUN)); then
  echo "DRY-RUN would wait for the CI run on the release commit (gh run list --commit, gh run watch --exit-status)"
else
  SHA="$(git rev-parse HEAD)"
  RUN_ID=""
  for _ in $(seq 1 30); do
    RUN_ID="$(timeout 60 gh run list --commit "$SHA" --workflow CI --json databaseId --jq '.[0].databaseId // empty')"
    [[ -n "$RUN_ID" ]] && break
    sleep 5
  done
  [[ -n "$RUN_ID" ]] || die "no CI run found for $SHA"
  timeout 1200 gh run watch "$RUN_ID" --exit-status || die "CI failed for $SHA: fix forward and release a patch, do not move the tag"
fi

# --- GitHub release -----------------------------------------------------------------------------
run timeout 120 gh release create "$TAG" --title "claude-watch $VERSION" --generate-notes --verify-tag

# --- Homebrew tap -------------------------------------------------------------------------------
URL="https://github.com/aioue/claude-watch/archive/refs/tags/$TAG.tar.gz"
if ((DRY_RUN)); then
  echo "DRY-RUN would download $URL, compute its sha256 and set url+sha256 in $TAP_DIR/$FORMULA"
  echo "DRY-RUN would run: brew style $FORMULA; git -C $TAP_DIR commit -m 'claude-watch $VERSION'; git -C $TAP_DIR push"
else
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  timeout 120 curl -fsSL --retry 3 -o "$TMP/src.tar.gz" "$URL"
  SHA256="$(shasum -a 256 "$TMP/src.tar.gz" | cut -d' ' -f1)"
  echo "sha256 $SHA256"
  sed -e "s|^\(  url \).*|\1\"$URL\"|" -e "s|^\(  sha256 \).*|\1\"$SHA256\"|" "$TAP_DIR/$FORMULA" >"$TMP/formula.rb"
  cp "$TMP/formula.rb" "$TAP_DIR/$FORMULA"
  if command -v brew >/dev/null; then
    (cd "$TAP_DIR" && brew style "$FORMULA")
  else
    echo "brew not found: skipping brew style"
  fi
  git -C "$TAP_DIR" add "$FORMULA"
  git -C "$TAP_DIR" commit -m "claude-watch $VERSION"
  timeout 60 git -C "$TAP_DIR" push
fi

# --- Verify with brew ---------------------------------------------------------------------------
if command -v brew >/dev/null; then
  run timeout 600 brew update
  run timeout 600 brew upgrade claude-watch
  run timeout 300 brew test claude-watch
else
  echo "brew not found: skipping brew upgrade/test"
fi
echo "Done: $TAG"
