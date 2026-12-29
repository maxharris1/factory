#!/usr/bin/env bash
# Supabase CLI 2.122.0. Pull the Linux amd64 manifests into the fresh
# daemon before bringing up any containers. A reset uses these same tags.
set -euo pipefail
root=$(cd "$(dirname "$0")" && pwd -P)
[[ $SUPABASE_INTERNAL_IMAGE_REGISTRY == ghcr.io ]]
[[ $DOCKER_HOST == "unix://$HOME/runtime/docker.sock" && -S $HOME/runtime/docker.sock && -O $HOME/runtime/docker.sock ]]
docker info --format '{{json .SecurityOptions}}' | grep -q rootless
log=$(mktemp)
trap 'rm -f "$log"' EXIT
while read -r tag digest rest; do
  [[ -z $rest && $tag =~ ^(edge-runtime|gotrue|kong|mailpit|postgres|postgrest|realtime|storage-api):v?[0-9.]+$ ]]
  [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
  service=${tag%:*}
  repo="ghcr.io/supabase/$service"
  echo "stage=pull-$service"
  if ! docker pull --platform linux/amd64 "$repo@$digest" >"$log" 2>&1; then
    bash "$root/diagnose.sh" /dev/null "$log"
    exit 1
  fi
  docker image tag "$repo@$digest" "ghcr.io/supabase/$tag"
done <"$root/images.lock"
echo 'service_images=ready'
