#!/usr/bin/env bash
# Supabase CLI 2.122.0. Pull the Linux amd64 manifests into the fresh
# daemon before bringing up any containers. A reset uses these same tags.
set -euo pipefail
root=$(cd "$(dirname "$0")" && pwd -P)
[[ $SUPABASE_INTERNAL_IMAGE_REGISTRY == ghcr.io ]]
[[ $DOCKER_HOST == "unix://$HOME/runtime/docker.sock" && -S $HOME/runtime/docker.sock && -O $HOME/runtime/docker.sock ]]
docker info --format '{{json .SecurityOptions}}' 2>/dev/null | grep -q rootless
log=$(mktemp)
trap 'rm -f "$log"' EXIT
postgres=
while read -r tag digest rest; do
  [[ -z $rest && $tag =~ ^(edge-runtime|gotrue|kong|mailpit|postgres|postgrest|realtime|storage-api):v?[0-9.]+$ ]]
  [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
  service=${tag%:*}
  repo="ghcr.io/supabase/$service"
  if [[ $service == postgres ]]; then postgres="$repo@$digest"; fi
  echo "stage=pull-$service"
  if ! docker pull --platform linux/amd64 "$repo@$digest" >"$log" 2>&1; then
    bash "$root/diagnose.sh" /dev/null "$log"
    exit 1
  fi
  if ! docker image tag "$repo@$digest" "ghcr.io/supabase/$tag" >"$log" 2>&1; then
    echo image_tag=failed
    bash "$root/diagnose.sh" /dev/null "$log"
    exit 1
  fi
done <"$root/images.lock"
echo 'service_images=ready'
# A successful pull does not exercise the OCI runtime. Use only the locked
# manifest, with no ports, network, host mounts, capabilities or CRM files.
[[ -n $postgres ]]
echo stage=container-probe
# Keep one 60-second budget for the single probe. Never echo Docker output.
probe="crm-probe-$(cat /proc/sys/kernel/random/uuid)"
deadline=$((SECONDS+60))
remove() {
  local label=$1
  shift
  if timeout 15 docker "$@" "$probe" >"$log" 2>&1; then
    echo "$label=removed"
  elif grep -Eqi 'no such (object|container|volume)' "$log"; then
    echo "$label=absent"
  else
    echo "$label=failed"
    return 1
  fi
}
cleanup() {
  local rc=$?
  trap - EXIT
  remove probe_cleanup rm -fv || rc=1
  remove probe_volume_cleanup volume rm || rc=1
  rm -f "$log"
  if ((rc)); then echo container_probe=failed; else echo container_probe=passed; fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

failure() {
  # Inspect only this probe. Classify errors privately, including daemon-side
  # messages which docker start may omit. No paths or free text in output.
  timeout 5 docker inspect --format '{{.State.Error}}' "$probe" >>"$log" 2>/dev/null || true
  if grep -Eqi 'apparmor|selinux' "$log"; then echo probe_error=security-profile
  elif grep -Eqi 'cgroup|systemd|dbus|session bus' "$log"; then echo probe_error=cgroup-or-session
  elif grep -Eqi 'user namespace|userns|uid_map|gid_map|subuid|subgid' "$log"; then echo probe_error=user-namespace
  elif grep -Eqi 'read-only file system|EROFS' "$log"; then echo probe_error=read-only
  elif grep -Eqi 'no such image|image .*not found|manifest unknown' "$log"; then echo probe_error=image
  elif grep -Eqi 'exec format|executable file not found|stat /bin/true|exec /bin/true' "$log"; then echo probe_error=entrypoint
  elif grep -Eqi 'volume' "$log"; then echo probe_error=volume
  elif grep -Eqi 'mount|overlay|snapshotter' "$log"; then echo probe_error=filesystem
  elif grep -Eqi 'no such file or directory|not found' "$log"; then echo probe_error=missing-file
  elif grep -Eqi 'unknown flag|invalid argument|invalid reference' "$log"; then echo probe_error=invalid-argument
  elif [[ ! -s $log ]]; then echo probe_error=no-output
  else echo probe_error=other
  fi
  bash "$root/diagnose.sh" /dev/null "$log"
  exit 1
}
step() {
  local phase=$1 remaining=$((deadline-SECONDS)) rc=0
  if ((remaining <= 0)); then
    echo "probe_${phase}=budget-exhausted"
    exit 1
  fi
  if [[ $phase == wait ]]; then
    status=$(timeout "$remaining" docker "$@" 2>"$log") || rc=$?
  else
    timeout "$remaining" docker "$@" >"$log" 2>&1 || rc=$?
  fi
  echo "probe_${phase}_rc=$rc"
  if ((rc)); then failure; fi
}
# Docker copies the image's data directory into a new volume during create, as
# it does for the Supabase database. Exercise that copy on a disposable volume.
step volume create "$probe"
step create --name "$probe" --pull=never --network=none --read-only --cap-drop ALL \
  --mount "type=volume,src=$probe,dst=/var/lib/postgresql/data" \
  --entrypoint /bin/true "$postgres"
step start "$probe"
step wait "$probe"
# docker wait can succeed even though the process failed. Only accept one
# canonical exit code. Ignore arbitrary stderr and malformed responses.
if [[ ! $status =~ ^(0|[1-9][0-9]{0,2})$ ]] || ((status > 255)); then
  echo probe_exit=unconfirmed
  failure
fi
echo "probe_exit=$status"
if ((status)); then
  timeout 5 docker logs --tail 5 "$probe" >>"$log" 2>&1 || true
  failure
fi
