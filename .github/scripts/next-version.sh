#!/usr/bin/env bash
# Prints "tag=vX.Y.Z" for the next release, or "tag=" when nothing changed.
# The version goes up by itself from the commit messages since the last tag:
#   "feat!: ..." or "BREAKING CHANGE" -> major, "feat: ..." -> minor, anything else -> patch.
set -euo pipefail
last=$(git tag --list 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | head -n1)
if [ -z "$last" ]; then
  echo "tag=v1.0.0"
  exit 0
fi
log=$(git log --format='%s%n%b' "$last"..HEAD)
if [ -z "$(git rev-list "$last"..HEAD)" ]; then
  echo "tag="
  exit 0
fi
IFS=. read -r major minor patch <<<"${last#v}"
if grep -qE '^[a-z]+(\([^)]*\))?!:|BREAKING CHANGE' <<<"$log"; then
  major=$((major + 1)); minor=0; patch=0
elif grep -qE '^feat(\([^)]*\))?:' <<<"$log"; then
  minor=$((minor + 1)); patch=0
else
  patch=$((patch + 1))
fi
echo "tag=v${major}.${minor}.${patch}"
