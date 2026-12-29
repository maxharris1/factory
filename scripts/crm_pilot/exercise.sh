#!/usr/bin/env bash
# Invoked only by the repository's isolated lane supervisor.
set -euo pipefail
umask 077
[[ ${LANE_CLAIM:-} == check-local-crm.* && ${CRM_PILOT_ROOT:-} == "$(pwd -P)" ]] || exit 2
[[ ${DOCKER_HOST:-} == unix:///* && -O ${DOCKER_HOST#unix://} ]] || exit 2
docker info --format '{{json .SecurityOptions}}' | grep -q rootless || exit 2
[[ $(readlink .factory-lane.lock) == "$LANE_CLAIM" ]] || exit 2
export PLAYWRIGHT_HTML_OPEN=never
case ${FACTORY_LANE_SLOT:-} in
  4)
    [[ $(git rev-parse HEAD) == 1f8d1123b274f7308ea60a976a5cf40dffcbbb58 ]]
    [[ ${VITE_SUPABASE_URL:-} == http://127.0.0.1:54421 ]]
    export PLAYWRIGHT_BASE_URL=http://127.0.0.1:5179
    project=atomic-crm-e2e-lane-4 ;;
  0)
    [[ ${CRM_PR_HEAD:-} =~ ^[0-9a-f]{40}$ && $(git rev-parse HEAD) == "$CRM_PR_HEAD" ]]
    [[ ${VITE_SUPABASE_URL:-} == http://127.0.0.1:54341 ]]
    export PLAYWRIGHT_BASE_URL=http://127.0.0.1:5175
    project=atomic-crm-e2e ;;
  *) exit 2 ;;
esac
[[ $(readlink "/tmp/check-local-crm-$project.claim") == "$LANE_CLAIM" ]]
db=supabase_db_$project
[[ $(docker inspect --format '{{index .Config.Labels "com.supabase.cli.project"}}' "$db") == "$project" ]]
grep -Fxq "project_id = \"$project\"" .supabase-e2e/supabase/config.toml
query(){ docker exec "$db" psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -Atc "$1"; }
q="select count(*) from public.contacts where last_name like 'Prospect-%'"
log=$(mktemp)
trap 'rm -f "$log"' EXIT
[[ $(query "$q") == 0 ]]
root=$(cd "$(dirname "$0")" && pwd -P)
node "$root/edge-check.mjs"
journey=0
if [[ $FACTORY_LANE_SLOT == 0 ]]; then
  for width in 1280 390; do
    rc=0
    bash "$root/settings.sh" "$width" >"$log" 2>&1 || rc=$?
    case $rc in
      0) echo "google_${width}=passed" ;;
      7) echo "google_${width}=failed"; journey=1 ;;
      *) echo "google_${width}=blocked"; journey=1 ;;
    esac
    # Even a failed scenario must allow independent regression on clean data.
    npx --no-install supabase db reset --local --workdir .supabase-e2e >"$log" 2>&1
    [[ $(query "$q") == 0 ]]
    node "$root/edge-check.mjs"
  done
fi
npx --no-install playwright test --reporter=list --workers=1 --retries=0 --no-deps e2e/account-roster.spec.ts e2e/prospect-list.spec.ts >"$log" 2>&1
grep -Eq '^  16 passed ' "$log"
[[ $(query "$q") == 24 ]]
echo browser_cases=16
echo synthetic_rows=24
npx --no-install supabase db reset --local --workdir .supabase-e2e >"$log" 2>&1
[[ $(query "$q") == 0 ]]
query "select count(*) > 0 from supabase_migrations.schema_migrations" |grep -qx t
echo reset_readback=ok
npx --no-install playwright test --reporter=list --workers=1 --retries=0 --project=prospect-list --no-deps e2e/prospect-list.spec.ts:318 >"$log" 2>&1
grep -Eq '^  2 passed ' "$log"
[[ $(query "$q") == 6 ]]
echo reseed_cases=2
echo reseed_rows=6
exit "$journey"
