# Releasing claude-watch

## Where the version lives

`__version__` in `src/claude_watch/__init__.py` is the only place. Nothing else repeats it.

- `pyproject.toml` declares `dynamic = ["version"]` and hatchling reads it from that file (`[tool.hatch.version]`), so `uv build` and `uv tool install` get the same number.
- `claude-watch --version` prints `__version__` directly. It does not use `importlib.metadata`, because the Homebrew copy (only `src/claude_watch` copied into libexec) and a plain `PYTHONPATH=src` checkout have no installed package metadata.
- `tests/test_version.py` checks that pyproject still points at `__init__.py` and that `--version` agrees.

## Versioning policy

Semver, from 1.0.0. Bump the major for breaking changes to flags or to output other tools read (`--json`, `--tmux`, `--statusline`), the minor for features, and the patch for fixes.

## Release

```bash
scripts/release.sh X.Y.Z --dry-run   # read-only checks and tests, prints every mutating step
scripts/release.sh X.Y.Z
```

It needs `gh` (logged in), `uvx`, push access to this repo and to the tap, and the tap cloned at `../homebrew-tap` (override with `TAP_DIR`). It:

1. Checks you are on a clean `main` equal to `origin/main`, that X.Y.Z is semver and greater than the current version, and that the tag does not exist.
2. Sets `__version__`, runs the tests and ruff.
3. Commits `release: vX.Y.Z`, creates an annotated tag, pushes `main` and the tag.
4. Waits for CI on that commit.
5. Creates the GitHub release with generated notes.
6. Downloads the tag tarball, updates `url` and `sha256` in `Formula/claude-watch.rb` in the tap, runs `brew style`, commits `claude-watch X.Y.Z` and pushes the tap.
7. Runs `brew upgrade claude-watch` and `brew test claude-watch` if brew is installed.

If the usage endpoint starts refusing requests, bump `USER_AGENT` in `src/claude_watch/usage.py` to the current Claude Code version before releasing.

## Manual fallback

The same steps by hand:

```bash
cd ~/src/github/homelab/external-repos/claude-watch
git switch main && git pull --ff-only
sed -i '' 's/^__version__ = ".*"/__version__ = "X.Y.Z"/' src/claude_watch/__init__.py   # GNU sed: drop the ''
PYTHONPATH=src python3 -m unittest discover -s tests -t .
uvx ruff check src tests && uvx ruff format --check src tests
git commit -am "release: vX.Y.Z"
git tag -a vX.Y.Z -m "claude-watch X.Y.Z"
git push origin main vX.Y.Z
gh run watch --exit-status        # pick the run for the release commit
gh release create vX.Y.Z --title vX.Y.Z --generate-notes --verify-tag

cd ../homebrew-tap
curl -fsSL https://github.com/aioue/claude-watch/archive/refs/tags/vX.Y.Z.tar.gz | shasum -a 256
# edit Formula/claude-watch.rb: set url to the new tag and sha256 to the value above
brew style Formula/claude-watch.rb
git commit -am "claude-watch X.Y.Z" && git push
```

## Verify

```bash
brew update && brew upgrade claude-watch && brew test claude-watch
claude-watch --version
uv tool install git+https://github.com/aioue/claude-watch@vX.Y.Z   # or uvx --from ... claude-watch --version
```

## Fixing a bad release

Never move or delete a published tag: Homebrew checksums and anyone who already installed it depend on it. Fix the problem on `main` and release the next patch (`X.Y.Z+1`). If the bad release is harmful, mark the GitHub release as a pre-release or edit its notes to point at the fix.
