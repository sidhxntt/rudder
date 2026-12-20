#!/usr/bin/env bash
# Read-only check that an Artifact Registry image digest can run on the GKE
# node architecture.
#
# Usage: check-image-arch.sh <region>-docker.pkg.dev/<project>/<repo>/<name>@sha256:<digest>
#
# Every Rudder GKE node pool uses an x86 machine family (see
# infra/gcp/terraform/variables.tf, node_machine_type), so images must provide
# linux/amd64. A plain `docker build` on an Apple Silicon Mac produces a
# linux/arm64 image instead; pushed to Artifact Registry and rolled out, it
# fails on every node with "exec format error". This script reads the image
# manifest (and, for a single-platform image, its config blob) through the
# Docker Registry HTTP API and refuses an image without the expected platform.
# It only performs GET requests; it never pushes, tags, or deletes anything.
#
# RUDDER_GKE_NODE_ARCH overrides the expected architecture (default amd64).
set -euo pipefail

image="${1:?Usage: check-image-arch.sh <registry>/<path>@sha256:<digest>}"
expected_arch="${RUDDER_GKE_NODE_ARCH:-amd64}"
expected_platform="linux/${expected_arch}"

fail() {
  printf 'Image architecture check failed: %s\n' "$*" >&2
  exit 1
}

for tool in gcloud curl jq; do
  command -v "$tool" >/dev/null || fail "$tool is required."
done

[[ "$image" == *"@sha256:"* ]] || fail "${image} is not an immutable @sha256 digest."
digest="${image##*@}"
name="${image%@*}"
host="${name%%/*}"
repository="${name#*/}"
[[ "$host" == *-docker.pkg.dev && "$repository" != "$name" ]] ||
  fail "${image} is not an Artifact Registry image."

accept='application/vnd.oci.image.index.v1+json'
accept+=', application/vnd.docker.distribution.manifest.list.v2+json'
accept+=', application/vnd.oci.image.manifest.v1+json'
accept+=', application/vnd.docker.distribution.manifest.v2+json'

# The access token is passed to curl on stdin (-H @-), so it never appears in
# the process list or in this script's output. curl does not forward a custom
# Authorization header to another host when a blob request is redirected to
# storage.
registry_get() {
  local path="$1"
  printf 'Authorization: Bearer %s\nAccept: %s\n' \
    "$(gcloud auth print-access-token)" "$accept" |
    curl --fail --silent --show-error --location --header @- \
      "https://${host}/v2/${repository}/${path}"
}

manifest="$(registry_get "manifests/${digest}")" ||
  fail "could not read the manifest for ${image}."

if jq -e 'has("manifests")' >/dev/null <<<"$manifest"; then
  # Multi-platform index. Attestation entries (platform unknown/unknown) are
  # ignored; at least one runnable entry must match the node platform.
  platforms="$(jq -r '[.manifests[].platform // empty
      | select(.os != "unknown")
      | "\(.os)/\(.architecture)"] | unique | join(", ")' <<<"$manifest")"
  if ! jq -e --arg arch "$expected_arch" \
    'any(.manifests[]; .platform.os == "linux" and .platform.architecture == $arch)' \
    >/dev/null <<<"$manifest"; then
    fail "${image} provides [${platforms:-none}] but GKE nodes need ${expected_platform}."
  fi
else
  config_digest="$(jq -er '.config.digest' <<<"$manifest")" ||
    fail "the manifest for ${image} has neither platform entries nor a config digest."
  config="$(registry_get "blobs/${config_digest}")" ||
    fail "could not read the image config for ${image}."
  platforms="$(jq -er '"\(.os)/\(.architecture)"' <<<"$config")" ||
    fail "the image config for ${image} does not name an OS and architecture."
  [[ "$platforms" == "$expected_platform" ]] ||
    fail "${image} is ${platforms} but GKE nodes need ${expected_platform}."
fi

printf 'Image architecture check passed: %s provides %s.\n' "$image" "$expected_platform"
