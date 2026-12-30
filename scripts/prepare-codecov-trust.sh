#!/usr/bin/env bash
# Fingerprint published at https://docs.codecov.com/docs/codecov-uploader
set -euo pipefail
fingerprint=27034E7FDB850E0BBC2C62FF806BB28AED779869
home=$(mktemp -d "$RUNNER_TEMP/codecov-gpg.XXXXXXXX")
curl --retry 3 -fsSL https://keybase.io/codecovsecops/pgp_keys.asc -o "$home/key.asc"
actual=$(gpg --homedir "$home" --batch --with-colons --show-keys "$home/key.asc" |
  awk -F: '$1 == "pub" {primary=1} primary && $1 == "fpr" {print $10; primary=0}')
if [[ "$actual" != "$fingerprint" ]]; then
  echo "::error::Unexpected Codecov signer. Review the published fingerprint before rotating trust." >&2
  exit 1
fi
printf '%s:6:\n' "$fingerprint" | gpg --homedir "$home" --batch --import-ownertrust
printf 'home=%s\n' "$home" >> "$GITHUB_OUTPUT"
