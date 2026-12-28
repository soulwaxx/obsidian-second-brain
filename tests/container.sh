#!/usr/bin/env bash
# Run the full Linux checks in a container before a push. Not release evidence: GitHub CI decides a merge.
#
#   bash tests/container.sh [python-version...]     default: the version CI tests, then the newest one
#   bash tests/container.sh --versions              print the tool versions read from the CI workflow
#
# The checks see a copy of the working tree (tracked and new files, not ignored ones). Nothing is
# mounted, so the container cannot change the checkout. CONTAINER_ENGINE selects docker (default) or podman.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
workflow=.github/workflows/test.yml
engine=${CONTAINER_ENGINE:-docker}

pin() { sed -n "s/^ *$1: '\([0-9.]*\)'\$/\1/p" "$workflow"; }
node=$(pin node-version) npm=$(pin NPM_VERSION) pi=$(pin PI_VERSION) claude=$(pin CLAUDE_VERSION)
# CI tests only the minimum Python version. This run is what covers the newest one: raise it here.
newest_python=3.15
python=$(pin python-version)
for value in "$node" "$npm" "$pi" "$claude" "$python"; do
  [ -n "$value" ] || { echo "container: cannot read the tool versions from $workflow" >&2; exit 1; }
done
pythons="$python $newest_python"
if [ "${1:-}" = --versions ]; then
  printf '%s\n' "NODE_VERSION=$node" "NPM_VERSION=$npm" "PI_VERSION=$pi" "CLAUDE_VERSION=$claude"
  for python in $pythons; do echo "PYTHON_VERSION=$python"; done
  exit
fi
if [ "$#" -gt 0 ]; then
  for python in "$@"; do
    [[ "$python" =~ ^[0-9]+\.[0-9]+$ ]] || { echo "container: not a Python version: '$python'" >&2; exit 2; }
  done
  pythons=$*
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/image"
cp tests/container.Dockerfile "$work/image/Dockerfile"
cp .github/requirements-ci.txt "$work/image/"
# A deleted but still tracked file is listed by Git and must not stop the copy. A name ending in "/" is a
# nested repository or worktree: copying it would include files that its own rules ignore.
git ls-files -z --cached --others --exclude-standard | while IFS= read -r -d '' file; do
  case $file in */) echo "container: skipping nested repository $file" >&2; continue ;; esac
  if [ -e "$file" ] || [ -L "$file" ]; then printf '%s\0' "$file"; fi
done > "$work/files"
COPYFILE_DISABLE=1 tar --null -T "$work/files" -cf "$work/source.tar"

for python in $pythons; do
  echo "== Linux container, Python $python"
  image=obsidian-second-brain-checks:$python
  "$engine" build --pull --tag "$image" --build-arg "NODE_VERSION=$node" --build-arg "PYTHON_VERSION=$python" \
    --build-arg "NPM_VERSION=$npm" --build-arg "PI_VERSION=$pi" --build-arg "CLAUDE_VERSION=$claude" "$work/image"
  "$engine" run --rm --interactive --init "$image" bash -euo pipefail -c '
    tar -xf -
    # CI tests a clean checkout, so the copy gets its own one-commit repository.
    git init -q -b main
    git add -A
    git -c user.name=checks -c user.email=checks@example.invalid commit -q -m "chore: container checks"
    bash -n hooks/wiki-session.sh tests/install-smoke.sh
    shellcheck tests/install-smoke.sh tests/container.sh
    npm run release:check
    npm run test:release
    npm ci --prefix .github/release-tools --ignore-scripts --no-fund
    node .github/release-tools/check.mjs
    npm install --ignore-scripts --no-package-lock --no-fund
    npm test
    npm run test:package
    npm run test:pi-runtime -- --require-runtime
    node tests/claude-effort-contract.mjs
    claude plugin validate .
    bash tests/install-smoke.sh
  ' < "$work/source.tar"
done
echo "Container checks passed: Python $pythons"
