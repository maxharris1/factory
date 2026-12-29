#!/usr/bin/env bash
# Print only literal labels. Stack output may contain local service credentials.
set -eu
proof=$1
log=$2
if grep -qx 'failure=boot:exited' "$proof"; then echo startup=boot-exited
elif grep -qx 'failure=api:unhealthy' "$proof"; then echo startup=api-timeout
elif grep -qx 'failure=app:unhealthy' "$proof"; then echo startup=app-timeout
elif grep -qx 'failure=setup:failed' "$proof"; then echo startup=install-build-failed
elif grep -qx 'failure=config:nonlocal' "$proof"; then echo startup=config-rejected
fi
for service in api app; do
  if grep -Eq "^${service}(_health)?=http://127[.]0[.]0[.]1:[0-9]+[^ ]* 200$" "$proof"; then
    echo "${service}_ready=yes"
  else
    echo "${service}_ready=unconfirmed"
  fi
done
if [[ ! -f $log ]]; then echo stack=not-observed
elif grep -Eqi 'no space left|disk quota exceeded' "$log"; then echo stack=disk
elif grep -Eqi 'x509:|certificate verification|unknown issuer' "$log"; then echo stack=tls
elif grep -Eqi 'toomanyrequests|rate limit|429 Too Many' "$log"; then echo stack=rate-limit
elif grep -Eqi 'pull access denied|manifest unknown|failed to pull|error pulling|failed to resolve reference' "$log"; then echo stack=image-pull
elif grep -Eqi 'operation not permitted|permission denied' "$log"; then echo stack=permission
elif grep -Eqi 'address already in use|port is already allocated' "$log"; then echo stack=port-busy
elif grep -Eqi 'unhealthy|failed health check' "$log"; then echo stack=unhealthy
elif grep -Eqi 'no such host|network is unreachable|connection refused|deadline exceeded|i/o timeout' "$log"; then echo stack=network
elif grep -Eqi 'started supabase local development setup' "$log"; then echo stack=started
else echo stack=unclassified
fi
