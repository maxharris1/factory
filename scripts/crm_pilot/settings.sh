#!/usr/bin/env bash
# Invoked inside exercise.sh, with both streams kept private.
set -euo pipefail
umask 077
[[ $1 == 1280 || $1 == 390 ]]
[[ $FACTORY_LANE_SLOT == 0 && $VITE_SUPABASE_URL == http://127.0.0.1:54341 ]]
settings=.supabase-e2e/supabase/functions/.env
grep -Fxq 'GOOGLE_CONNECT_MODE=test' "$settings"
grep -Fxq 'CRM_INVITE_DELIVERY=none' "$settings"
grep -Fxq 'GOOGLE_OAUTH_AUTH_URL=http://127.0.0.1:54341/functions/v1/google-connect/simulated-consent' "$settings"
grep -Fxq 'GOOGLE_DESIGNATED_ACCOUNTS=sales@example.invalid,events@example.invalid' "$settings"
seed=$(mktemp)
trap 'rm -f "$seed"' EXIT
sed -n '/^import { createClient }/,/^SEED$/p' skills/verify-aut0-crm/features/workspace-access.md |
  sed '/^SEED$/,$d' >"$seed"
[[ $(sha256sum "$seed" | cut -d' ' -f1) == e2c69cfca216aa79610c382979903367a9eda1ab765fd84a79adef3d12d9074a ]]
root=$(cd "$(dirname "$0")" && pwd -P)
# Never log the generated synthetic sign-ins. A seed failure is a setup gap.
node --env-file=.env.e2e --input-type=module <"$seed" |
  node --env-file=.env.e2e "$root/settings.mjs" "$1"
