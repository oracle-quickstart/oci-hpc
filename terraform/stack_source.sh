#!/usr/bin/env bash
set -euo pipefail

revision=
describe=
if [[ -e "$1/.git" ]]; then
  revision=$(git -C "$1" rev-parse HEAD)
  describe=$(git -C "$1" describe --tags --match 'v[0-9]*' --exclude '*[-_]*' --always)
fi

# Git refs cannot contain backslashes or control characters; escape JSON quotes.
printf '{"revision":"%s","describe":"%s"}\n' "$revision" "${describe//\"/\\\"}"
