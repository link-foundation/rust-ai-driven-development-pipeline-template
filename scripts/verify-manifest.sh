#!/usr/bin/env bash
set -euo pipefail

for tag in "$RELEASE_VERSION" latest; do
  ref="$DOCKERHUB_IMAGE:$tag"
  echo "Checking linux/amd64 and linux/arm64 in $ref"
  docker buildx imagetools inspect --raw "$ref" | jq -es '
    length == 1 and (.[0] |
      .schemaVersion == 2 and (.manifests | type == "array") and
      ([.manifests[]
        | select(.mediaType == "application/vnd.oci.image.manifest.v1+json" or
                 .mediaType == "application/vnd.docker.distribution.manifest.v2+json")
        | select(has("artifactType") | not)
        | select(.annotations["vnd.docker.reference.type"] != "attestation-manifest")
        | select(.digest | type == "string" and test("^sha256:[a-f0-9]{64}$"))]
       | group_by(.digest)
       | map(map([.platform.os, .platform.architecture]) | unique | select(length == 1) | .[0])
       | index([["linux","amd64"]]) != null and index([["linux","arm64"]]) != null))
  ' || { echo "::error::Cannot verify both platforms in $ref"; exit 1; }
done
