#!/usr/bin/env bash
# Release prowl-bench to PyPI from a local machine (GitHub Actions is off for
# this repo). Run from a clean checkout of main:
#
#   scripts/release.sh            # checks, builds, smoke-tests; no upload
#   scripts/release.sh --publish  # same, then uploads and tags v<version>
#
# Upload auth: uv reads UV_PUBLISH_TOKEN, or prompts for it (user __token__).
# Never pass the token as an argument.
set -euo pipefail
cd "$(dirname "$0")/.."

version=$(grep -Po '__version__ = "\K[^"]+' src/prowl_bench/__init__.py)
tag="v$version"
echo "prowl-bench $version"

[ "$(git branch --show-current)" = main ] || { echo "not on main"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "working tree not clean"; exit 1; }
! git rev-parse -q --verify "refs/tags/$tag" >/dev/null || { echo "tag $tag already exists"; exit 1; }
curl -sf "https://pypi.org/pypi/prowl-bench/$version/json" >/dev/null && { echo "$version already on PyPI"; exit 1; }

uv run --extra dev ruff check src tests
uv run --extra dev ruff format --check src tests
uv run --extra dev pytest tests -q

rm -rf dist && uv build
tmp=$(mktemp -d)
uv venv -q "$tmp/venv"
uv pip install -q --python "$tmp/venv/bin/python" dist/*.whl
[ "$("$tmp/venv/bin/prowl-bench" --version)" = "prowl-bench $version" ]
"$tmp/venv/bin/prowl-bench" templates >/dev/null
rm -rf "$tmp"
echo "build OK: $(ls dist)"

if [ "${1:-}" = --publish ]; then
  uv publish
  git tag -a "$tag" -m "prowl-bench $version"
  git push origin "$tag"
  echo "published $version and pushed $tag"
else
  echo "dry run: pass --publish to upload"
fi
