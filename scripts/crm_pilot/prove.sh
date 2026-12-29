#!/usr/bin/env bash
# Run only on an ephemeral Linux runner under its dedicated verification user.
set -euo pipefail
umask 077
# The job log is public. Tool errors can name paths and IDs, so only the fixed
# labels on stdout leave this script.
exec 2>/dev/null
root=$(cd "$(dirname "$0")" && pwd -P)
revision=1f8d1123b274f7308ea60a976a5cf40dffcbbb58
slot=4
if [[ -v CRM_PR_HEAD ]]; then
  [[ $CRM_PR_HEAD =~ ^[0-9a-f]{40}$ ]]
  revision=$CRM_PR_HEAD
  slot=0
fi
[[ $(id -un) == crmproof && $HOME == /home/crmproof && $PWD == "$HOME" ]]
[[ ! -r /var/run/docker.sock && ! -w /var/run/docker.sock ]]
[[ $XDG_RUNTIME_DIR == "$HOME/runtime" && -O $XDG_RUNTIME_DIR && -d $XDG_RUNTIME_DIR && ! -L $XDG_RUNTIME_DIR ]]
[[ $(stat -c %a "$XDG_RUNTIME_DIR") == 700 && ! -e $XDG_RUNTIME_DIR/docker.sock && ! -L $XDG_RUNTIME_DIR/docker.sock ]]
[[ $(node -p 'process.versions.node.split(".")[0]') == 24 ]]
export DOCKER_HOST="unix://$XDG_RUNTIME_DIR/docker.sock"
echo 'stage=private-daemon'
# Keep the user bus and its runtime scoped to service management and dockerd.
session=/run/user/$(id -u)
[[ -d $session && -O $session && ! -L $session && $(stat -c %a "$session") == 700 ]]
bus="unix:path=$session/bus"
unit=crmproof-docker.service
user_session() {
  env XDG_RUNTIME_DIR="$session" DBUS_SESSION_BUS_ADDRESS="$bus" "$@"
}
user_session systemctl --user start dbus.socket
[[ -S $session/bus && -O $session/bus ]]
user_session busctl --user --no-pager list >/dev/null
echo user_bus=ready
# A default ACL on the home can name IDs outside the user namespace. Image
# directories inherit it, and copying it onto a new volume fails with EINVAL.
data_root=$HOME/docker-data
private_data_root() {
  local access default
  mkdir -m 700 "$data_root" &&
    access=$(getfacl -cpa "$data_root") &&
    setfacl -k "$data_root" &&
    default=$(getfacl -cpd "$data_root") &&
    [[ -z $default && $(getfacl -cpa "$data_root") == "$access" ]] &&
    [[ -O $data_root && $(stat -c %a "$data_root") == 700 ]]
}
if ! private_data_root; then
  echo data_root=failed
  exit 1
fi
echo data_root=private
if ! home_acl=$(getfacl -cpd "$HOME"); then
  echo home_default_acl=failed
  exit 1
fi
if [[ -n $home_acl ]]; then echo home_default_acl=present; else echo home_default_acl=absent; fi
stop_daemon() {
  local rc=$?
  trap - EXIT
  if user_session systemctl --user stop "$unit"; then
    echo daemon_cleanup=stopped
  else
    echo daemon_cleanup=failed
    rc=1
  fi
  exit "$rc"
}
trap stop_daemon EXIT
user_session systemd-run --user --quiet --unit="$unit" \
  --property=Delegate=yes --property=Type=exec --property=UMask=0077 \
  --property=KillMode=mixed --property=TimeoutStopSec=30s \
  --property="WorkingDirectory=$HOME" --property="StandardOutput=append:$HOME/daemon.log" \
  --property=StandardError=inherit -- /usr/bin/env -i HOME="$HOME" USER=crmproof PATH="$PATH" \
  XDG_RUNTIME_DIR="$session" DBUS_SESSION_BUS_ADDRESS="$bus" \
  "$HOME/bin/dockerd-rootless.sh" --host="$DOCKER_HOST" --exec-opt native.cgroupdriver=systemd --data-root="$data_root"
[[ $(user_session systemctl --user show --property=Delegate --value "$unit") == yes ]]
echo delegation=enabled
for _ in {1..60}; do
  if ! user_session systemctl --user is-active --quiet "$unit"; then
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
[[ $(docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}') == 'systemd 2' ]]
echo cgroup_driver=systemd-v2
reported_root=$(docker info --format '{{.DockerRootDir}}')
[[ $reported_root == "$data_root" ]]
if ! driver=$(docker info --format '{{.Driver}}'); then
  echo storage_driver=failed
  exit 1
fi
case $driver in
  overlay2) echo storage_driver=overlay2 ;;
  fuse-overlayfs) echo storage_driver=fuse-overlayfs ;;
  vfs) echo storage_driver=vfs ;;
  *) echo storage_driver=other ;;
esac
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
if [[ $slot == 0 ]]; then
  git fetch -q --no-tags --depth=1 https://github.com/aut0-code/aut0-crm.git refs/pull/414/head
  bash "$root/check-source.sh" "$revision" || { echo source=refused; exit 1; }
else
  git fetch -q --depth=1 https://github.com/aut0-code/aut0-crm.git "$revision"
fi
git checkout -q --detach FETCH_HEAD
[[ $(git rev-parse HEAD) == "$revision" ]]
echo "revision=$revision"
export CRM_PILOT_ROOT="$PWD" FACTORY_LANE_SLOT="$slot" CHECK_LOCAL_CRM_TIMEOUT=1500 CI=true HUSKY=0 NO_COLOR=1
# Keep the tracked checkout intact. Bind the narrow launcher to this process only.
export PILOT_NPX
PILOT_NPX=$(command -v npx)
[[ $PILOT_NPX == /* && -x $root/bin/npx ]]
export PATH="$root/bin:$PATH"
echo 'stage=isolated-browser'
result=0
sh scripts/check-local-crm.sh bash "$root/exercise.sh" >../proof.txt 2>../private.log || result=$?
# Keep raw service, test and environment output off the public Actions log.
grep -Ex '(edge_(users|google_connect)=(ready|boot-error|connection-error|response-error|timeout|oversize|unexpected-http-[0-9]{3})|google_(1280|390)=(passed|failed|blocked)|browser_cases=16|synthetic_rows=24|reset_readback=ok|reseed_cases=2|reseed_rows=6|teardown=(failed|stopped|not-started))' ../proof.txt || true
bash "$root/diagnose.sh" ../proof.txt "$HOME/stack.log"
if [[ $result == 4 ]]; then
  bash "$root/boot-status.sh" "$HOME/stack.log" || echo service_events=unavailable
fi
echo "supervisor_exit=$result"
empty_daemon
echo daemon_empty=yes
[[ $result == 0 ]]
for line in result=PASS "revision=$revision" "lane_slot=$slot" edge_users=ready edge_google_connect=ready \
  browser_cases=16 synthetic_rows=24 reset_readback=ok reseed_cases=2 reseed_rows=6 teardown=stopped; do
  grep -Fxq "$line" ../proof.txt
done
[[ -f "$HOME/stack.log" ]]
if [[ $slot == 0 ]]; then
  for width in 1280 390; do
    grep -Fxq "google_${width}=passed" ../proof.txt
  done
  [[ $(git ls-remote --exit-code https://github.com/aut0-code/aut0-crm.git refs/pull/414/head | cut -f1) == "$revision" ]]
fi
