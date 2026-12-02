#!/usr/bin/env bash
# Materialize the audited commit separately from the workflow and tool scripts.
set -euo pipefail

[[ "$AUDITED_SHA" =~ ^[0-9a-f]{40}$ ]]
if ! git cat-file -e "$AUDITED_SHA^{commit}" 2>/dev/null; then
  # Checkout does not persist credentials. Authenticate only this fetch.
  authorization="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
  printf '::add-mask::%s\n' "$authorization"
  git -c "http.extraHeader=AUTHORIZATION: basic $authorization" \
    fetch --no-tags --depth=1 origin "$AUDITED_SHA"
fi

snapshot="${RUNNER_TEMP:?}/audited-source"
git -c core.hooksPath=/dev/null worktree add --detach "$snapshot" "$AUDITED_SHA"
test "$(git -C "$snapshot" rev-parse HEAD)" = "$AUDITED_SHA"
