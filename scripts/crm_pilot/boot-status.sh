#!/usr/bin/env bash
# Only literal phase names and eight fixed service names can reach the job log.
# A stopped container can be normal teardown. Report milestones, never blame a service.
set -eu
log=$1
if [[ -f $HOME/stack.exit ]] && grep -qx 0 "$HOME/stack.exit"; then echo supabase_start=passed
elif [[ -f $HOME/stack.exit ]] && grep -Eq '^[1-9][0-9]{0,2}$' "$HOME/stack.exit"; then echo supabase_start=failed
else echo supabase_start=unconfirmed
fi
if [[ ! -s $log ]]; then echo boot_phase=no-output
elif grep -q '^Seeding data from ' "$log"; then echo boot_phase=seed
elif grep -q '^Applying migration ' "$log"; then echo boot_phase=migration
elif grep -q '^Seeding globals ' "$log"; then echo boot_phase=roles
elif grep -Eq '^Initiali[sz]ing schema' "$log"; then echo boot_phase=schema
elif grep -q '^Starting database' "$log"; then echo boot_phase=database
else echo boot_phase=before-database-marker
fi
# The probe succeeded before stack launch. Use only failed create/start
# handlers on this disposable daemon as a separate, corroborating signal.
if [[ -f $HOME/stack.exit ]] && grep -Eq '^[1-9][0-9]{0,2}$' "$HOME/stack.exit"; then
  classifier="$(dirname "$0")/container-error.awk"
  classify() {
    [[ -f $1 && ! -L $1 && -O $1 ]] || return 0
    LC_ALL=C timeout 5 awk -v daemon="$2" -f "$classifier" <"$1" 2>/dev/null || echo container_diagnostic=unavailable
  }
  classify "$log" 0
  classify "$HOME/daemon.log" 1
fi
if [[ ! -S $HOME/runtime/docker.sock || ! -O $HOME/runtime/docker.sock ||
      ${DOCKER_HOST:-} != "unix://$HOME/runtime/docker.sock" ]]; then
  echo service_events=unavailable
  exit 0
fi
# The private daemon is fresh. Read only its bounded history, after teardown.
# Never include arbitrary names, event JSON, arguments or errors in output.
# Include events in the current second, even on an immediate boot failure.
if ! events=$(timeout 8 docker events --since 0 --until "$(date +%s.%N)" \
    --filter type=container --filter label=com.supabase.cli.project=atomic-crm-e2e-lane-4 \
    --format '{{.Action}} {{index .Actor.Attributes "name"}}' 2>/dev/null); then
  echo service_events=unavailable
  exit 0
fi
for service in db kong auth rest inbucket realtime storage edge_runtime; do
  name="supabase_${service}_atomic-crm-e2e-lane-4"
  if grep -Fxq "health_status: healthy $name" <<<"$events"; then phase=healthy
  elif grep -Fxq "start $name" <<<"$events"; then phase=started
  elif grep -Fxq "create $name" <<<"$events"; then phase=created
  else phase=unobserved
  fi
  echo "service_${service}=$phase"
done
