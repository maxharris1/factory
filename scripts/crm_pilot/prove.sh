#!/usr/bin/env bash
# Run only on an ephemeral Linux runner under its dedicated verification user.
set -euo pipefail
umask 077
root=$(cd "$(dirname "$0")" && pwd -P)
revision=1f8d1123b274f7308ea60a976a5cf40dffcbbb58
[[ $(id -un) == crmproof && $HOME == /home/crmproof && $PWD == "$HOME" ]]
[[ ! -r /var/run/docker.sock && ! -w /var/run/docker.sock ]]
[[ $XDG_RUNTIME_DIR == "$HOME/runtime" && -O $XDG_RUNTIME_DIR && ! -e $XDG_RUNTIME_DIR/docker.sock ]]
[[ $(node -p 'process.versions.node.split(".")[0]') == 24 ]]
export DOCKER_HOST="unix://$XDG_RUNTIME_DIR/docker.sock"
echo 'stage=private-daemon'
dockerd-rootless.sh >daemon.log 2>&1 &
daemon=$!
trap 'kill -TERM "$daemon" 2>/dev/null || true' EXIT
for _ in {1..60}; do
  if ! kill -0 "$daemon" 2>/dev/null; then
    if grep -qi 'operation not permitted' daemon.log; then
      echo 'daemon_error=permission'
    elif grep -qi 'no space left' daemon.log; then
      echo 'daemon_error=disk'
    else
      echo 'daemon_error=startup'
    fi
    exit 1
  fi
  if docker info >/dev/null 2>&1; then break; fi
  sleep 1
done
[[ -O $XDG_RUNTIME_DIR/docker.sock && -S $XDG_RUNTIME_DIR/docker.sock ]]
docker info --format '{{json .SecurityOptions}}' | grep -q rootless
empty_daemon() {
  local containers volumes
  containers=$(docker ps -aq) || return 1
  volumes=$(docker volume ls -q) || return 1
  [[ -z $containers && -z $volumes ]]
}
empty_daemon
export SUPABASE_INTERNAL_IMAGE_REGISTRY=ghcr.io
if ! bash "$root/prepare-images.sh"; then
  if empty_daemon; then echo daemon_empty=yes; else echo daemon_empty=no; fi
  exit 1
fi
empty_daemon || exit 1
echo 'stage=pinned-source'
# Container users map to subordinate UIDs. Let them read bind-mounted files
# while keeping the home and runtime directories private to the test account.
[[ $(stat -c %a "$HOME") == 700 && $(stat -c %a "$XDG_RUNTIME_DIR") == 700 ]]
umask 022
git init -q crm
cd crm
git fetch -q --depth=1 https://github.com/aut0-code/aut0-crm.git "$revision"
git checkout -q --detach FETCH_HEAD
[[ $(git rev-parse HEAD) == "$revision" ]]
echo "revision=$revision"
export CRM_PILOT_ROOT="$PWD" FACTORY_LANE_SLOT=4 CHECK_LOCAL_CRM_TIMEOUT=1500 CI=true HUSKY=0 NO_COLOR=1
# Keep the tracked checkout intact. Bind the narrow launcher to this process only.
export PILOT_NPX
PILOT_NPX=$(command -v npx)
[[ $PILOT_NPX == /* && -x $root/bin/npx ]]
export PATH="$root/bin:$PATH"
echo 'stage=isolated-browser'
result=0
sh scripts/check-local-crm.sh bash "$root/exercise.sh" >../proof.txt 2>../private.log || result=$?
# Keep raw service, test and environment output off the public Actions log.
grep -Ex '(edge_(users|google_connect)=(ready|boot-error|connection-error|response-error|timeout|oversize|unexpected-http-[0-9]{3})|browser_cases=16|synthetic_rows=24|reset_readback=ok|reseed_cases=2|reseed_rows=6|teardown=(failed|stopped|not-started))' ../proof.txt || true
bash "$root/diagnose.sh" ../proof.txt "$HOME/stack.log"
if [[ $result == 4 ]]; then
  bash "$root/boot-status.sh" "$HOME/stack.log" || echo service_events=unavailable
fi
echo "supervisor_exit=$result"
empty_daemon
echo daemon_empty=yes
[[ $result == 0 ]]
for line in result=PASS "revision=$revision" lane_slot=4 edge_users=ready edge_google_connect=ready \
  browser_cases=16 synthetic_rows=24 reset_readback=ok reseed_cases=2 reseed_rows=6 teardown=stopped; do
  grep -Fxq "$line" ../proof.txt
done
[[ -f "$HOME/stack.log" ]]
echo 'isolated_crm_trial=passed'
