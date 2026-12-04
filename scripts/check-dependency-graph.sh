#!/usr/bin/env bash
# Probe the comparison API before dependency-review. Transient API failures are
# unknown, never evidence that an administrator disabled the dependency graph.
set -euo pipefail
[ "$#" -ge 2 ] && [ "$#" -le 3 ] || { echo "usage: $0 BASE HEAD [--require]" >&2; exit 2; }
: "${REPO:?REPO is required}"
base="$1"; head="$2"; required="${3:-}"
[ -z "$required" ] || [ "$required" = --require ] || exit 2
attempts="${DEPENDENCY_GRAPH_ATTEMPTS:-3}"
delay="${DEPENDENCY_GRAPH_RETRY_DELAY_SECONDS:-${DEPENDENCY_GRAPH_RETRY_SECONDS:-2}}"
if [[ ! "$attempts" =~ ^[1-5]$ || ! "$delay" =~ ^([0-9]|1[0-5])$ ]]; then
  echo 'Invalid dependency graph retry configuration (1–5 attempts, 0–15 seconds between attempts).' >&2
  exit 2
fi

stderr=$(mktemp)
trap 'rm -f -- "$stderr"' EXIT
state=unknown
for ((attempt=1; attempt<=attempts; attempt++)); do
  status=0
  response="$(timeout 20s gh api "repos/${REPO}/dependency-graph/compare/${base}...${head}" 2>"$stderr")" || status=$?
  diagnostic=$(<"$stderr")
  if [ "${DEPENDENCY_GRAPH_DEBUG:-0}" = 1 ]; then
    printf 'Dependency graph probe %s/%s (exit %s), response %q, diagnostic %q\n' \
      "$attempt" "$attempts" "$status" "$response" "$diagnostic" >&2
  fi

  if [[ "$status" == 0 ]] && jq -es '
    length == 1 and (.[0] | type == "array" and all(.[];
      type == "object" and (.change_type == "added" or .change_type == "removed") and
      ([.manifest, .name, .ecosystem, .version] | all(.[]; type == "string"))))
  ' <<<"$response" >/dev/null 2>&1; then
    state=enabled
    break
  fi
  reason='unexpected API response'
  if [[ "$status" != 0 ]]; then
    message=$(jq -er '.message | strings' <<<"$response" 2>/dev/null) || message=
    if grep -qiE 'rate.?limit|abuse|retry.after|\(HTTP 429\)' <<<"$diagnostic $message"; then
      reason='API rate limit'
    elif grep -qiE '\(HTTP 5[0-9]{2}\)|connection (reset|refused|aborted)|timed? out|timeout' \
        <<<"$diagnostic $message" || [[ "$status" == 124 ]]; then
      reason='GitHub API or network unavailable'
    elif grep -qE '\(HTTP (403|404)\)' <<<"$diagnostic"; then
      if grep -qixE '((gh: )?((the |repository )?dependency graph) (is |has been )?(disabled|not enabled)( (for|on) (this|the) repository)?[.!]?)( \(HTTP (403|404)\))?' \
          <<<"$message"$'\n'"$diagnostic"; then
        state=disabled
        break
      fi
      reason='API access denied or repository not visible'
    fi
  fi
  echo "Dependency graph probe $attempt/$attempts was inconclusive ($reason)." >&2
  if [ "$attempt" -lt "$attempts" ]; then sleep "$delay"; fi
done
enabled=false
[ "$state" != enabled ] || enabled=true
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  printf 'state=%s\nenabled=%s\n' "$state" "$enabled" >> "$GITHUB_OUTPUT"
fi
case "$state" in
  enabled) echo 'Dependency graph comparison is available.';;
  disabled)
    message="Enable Dependency graph at https://github.com/${REPO}/settings/security_analysis so Dependency Review can run."
    if [ "$required" = --require ]; then echo "::error::$message"; exit 1; fi
    echo "::warning::$message Skipping Dependency Review for this pull request.";;
  unknown)
    echo '::error::Dependency graph availability is unknown after retries. Check GitHub API connectivity, permissions and rate limits. Set DEPENDENCY_GRAPH_DEBUG=1 to see raw responses.'
    exit 1;;
esac
