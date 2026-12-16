#!/usr/bin/env bash
# Keep npm's diagnostics and exit code, including on the final attempt.
set -uo pipefail
log=$(mktemp) || exit 1
trap 'rm -f "$log"' EXIT
for attempt in 1 2 3; do
  "$@" 2>&1 | tee "$log"
  status=${PIPESTATUS[0]}
  if (( status == 0 || attempt == 3 )) ||
    ! grep -Eq '\b(ENETUNREACH|ECONNRESET|EAI_AGAIN|ETIMEDOUT|ECONNREFUSED|E50[234])\b' "$log"; then
    exit "$status"
  fi
  sleep "$((attempt * 3))"
done
