#!/bin/bash
# Weekly WSL maintenance steps, run inside Ubuntu-24.04 by weekly.ps1 via
#   wsl.exe -d Ubuntu-24.04 -u <user> --exec /bin/bash -c "echo <b64> | base64 -d | bash -s -- <step> [args]"
# Steps (user):
#   usage            (root)    print bytes used on /
#   cleanup [--dry-run] (root) /tmp >24h & not held, npm+deno caches, old playwright,
#                              dangling docker images, apt-get clean, fstrim
#   drain            (factory) read-only: exit 0 if idle, 10 if busy (prints why)
#   dbbackup         (factory) orch db-backup weekly-compact --db <dispatcher db>
#   stop-services    (factory) self-heal, poller, waiters, webhook stop (deploy scripts)
#   start-services   (factory) same, start
#   pidns            (factory) update ~/.config/factory/host-pidns if the namespace changed
#   summary <b64>    (factory) write (base64 text) maint-weekly-last.txt
set -u
unset COLUMNS LINES
export PATH=/home/factory/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
FH=/home/factory
DEPLOY=$FH/factory/deploy
STATE=$FH/.local/state/factory
DB=$STATE/orch.db
PY=$FH/.local/share/factory/venv/bin/python
step=${1:-}; shift || true

need_user() { [ "$(id -un)" = "$1" ] || { echo "step $step must run as $1 (is $(id -un))"; exit 2; }; }

running_job_ids() {
  "$PY" - "$DB" <<'PY' 
import sqlite3, sys
c = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True, timeout=10)
for (i,) in c.execute("select id from jobs where state in ('running','claimed')"):
    print(i)
PY
}

case "$step" in
usage)
  df -B1 --output=used / | tail -1 | tr -d ' ' ;;

cleanup)
  need_user root
  DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
  [ $DRY = 1 ] && echo "DRY RUN: nothing is deleted"
  B0=$(df -B1 --output=used / | tail -1)
  echo "used before: $(numfmt --to=iec "$B0")"
  PSIDS=$(ps -ww -eo args | grep -oE '\b[0-9a-f]{32}\b' | sort -u)
  DBIDS=$(running_job_ids)
  IDS=$(printf '%s\n%s\n' "$DBIDS" "$PSIDS" | grep -E '^[0-9a-f]{32}$' | sort -u)
  echo "protected job ids: $(echo $IDS | wc -w) (db running: $(echo $DBIDS | wc -w), in process args: $(echo $PSIDS | wc -w))"
  HELD=$( { for p in /proc/[0-9]*; do
      readlink "$p"/cwd 2>/dev/null; readlink "$p"/root 2>/dev/null
      for f in "$p"/fd/*; do readlink "$f" 2>/dev/null; done
      awk '{print $6}' "$p"/maps 2>/dev/null
    done; awk 'NR>1{print $8}' /proc/net/unix; } | grep '^/tmp/' | cut -d/ -f3 | sed 's/ (deleted)$//' | sort -u)
  echo "held top-level /tmp entries: $(echo "$HELD" | grep -c .)"
  SKIPRE='^(\.X11-unix|\.ICE-unix|\.font-unix|\.XIM-unix|\.Test-unix|systemd-private-.*|orch-ssh-.*|tmux-.*|snap-private-tmp|ssh-.*|\.wsl.*|wsl.*)$'
  del=0; kr=0; kh=0; ki=0; ko=0; freed=0
  shopt -s dotglob nullglob
  for p in /tmp/*; do
    n=${p#/tmp/}
    if [[ "$n" =~ $SKIPRE ]]; then ko=$((ko+1)); continue; fi
    if [ -S "$p" ] || mountpoint -q "$p" 2>/dev/null; then ko=$((ko+1)); continue; fi
    if grep -qxF -- "$n" <<<"$HELD"; then kh=$((kh+1)); continue; fi
    hit=0; for id in $IDS; do [[ "$n" == *"$id"* ]] && { hit=1; break; }; done
    [ $hit = 1 ] && { ki=$((ki+1)); continue; }
    if [ -n "$(find "$p" -xdev -newermt '-24 hours' -print -quit 2>/dev/null)" ]; then kr=$((kr+1)); continue; fi
    if [ -d "$p" ] && [ -n "$(find "$p" -xdev -type s -print -quit 2>/dev/null)" ]; then ko=$((ko+1)); continue; fi
    sz=$(du -sxb "$p" 2>/dev/null | cut -f1); sz=${sz:-0}
    [ "$sz" -gt 104857600 ] && echo "rm $(numfmt --to=iec "$sz") $p"
    if [ $DRY = 1 ]; then del=$((del+1)); freed=$((freed+sz))
    else rm -rf --one-file-system -- "$p" && { del=$((del+1)); freed=$((freed+sz)); }; fi
  done
  echo "/tmp: $([ $DRY = 1 ] && echo 'would delete' || echo deleted) $del entries ($(numfmt --to=iec $freed)); kept recent=$kr held=$kh job-id=$ki other=$ko"
  CF=0
  rmc() { local d=$1 s; [ -d "$d" ] || return 0; s=$(du -sxb "$d" 2>/dev/null | cut -f1); s=${s:-0}; CF=$((CF+s))
    echo "$([ $DRY = 1 ] && echo 'would rm' || echo rm) $(numfmt --to=iec "$s") $d"; [ $DRY = 1 ] || rm -rf --one-file-system -- "$d"; }
  for d in /root/.npm/_cacache /home/*/.npm/_cacache /root/.cache/deno /home/*/.cache/deno; do rmc "$d"; done
  for pw in /root/.cache/ms-playwright /home/*/.cache/ms-playwright; do
    [ -d "$pw" ] || continue
    for kind in $(ls "$pw" | grep -E -- '-[0-9]+$' | sed -E 's/-[0-9]+$//' | sort -u); do
      for old in $(ls -d "$pw/$kind"-* 2>/dev/null | grep -E -- "/$kind-[0-9]+$" | sort -V | head -n -1); do rmc "$old"; done
    done
  done
  echo "caches: $([ $DRY = 1 ] && echo 'would free' || echo freed) $(numfmt --to=iec $CF)"
  if command -v docker >/dev/null && [ "$(docker info --format '{{.Name}}' 2>/dev/null)" = "$(hostname)" ]; then
    if [ $DRY = 1 ]; then echo "docker dangling images: $(docker images -f dangling=true -q | wc -l) (would prune)"
    else echo "docker: $(docker image prune -f 2>&1 | tail -1)"; fi
  else echo "docker: local daemon not reachable; skipped"; fi
  if [ $DRY = 1 ]; then echo "apt cache: $(du -sh /var/cache/apt/archives 2>/dev/null | cut -f1) (would apt-get clean)"; echo "fstrim: would run fstrim -av"
  else apt-get clean && echo "apt cleaned"; sync
    B1=$(df -B1 --output=used / | tail -1); echo "used after: $(numfmt --to=iec "$B1"); freed $(numfmt --to=iec $((B0-B1)))"
    echo "fstrim: $(fstrim -av 2>&1 | tr '\n' ' ')"; fi ;;

drain)
  need_user factory
  busy=0
  if [ ! -r "$DB" ]; then echo "BUSY: cannot read $DB"; exit 10; fi
  out=$("$PY" - "$DB" <<'PY' 2>&1
import sqlite3, sys
c = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True, timeout=30)
rows = c.execute("select repo, ticket_id, action, recipient, state from jobs where state in ('running','claimed')").fetchall()
q = c.execute("select count(*) from jobs where state='queued'").fetchone()[0]
print("active=%d queued=%d" % (len(rows), q))
for r in rows: print("  job %s#%s %s on %s (%s)" % r)
PY
) || { echo "BUSY: db check failed: $out"; exit 10; }
  echo "$out"
  echo "$out" | grep -q '^active=0 ' || busy=1
  jr=$(pgrep -fc '/home/factory/factory/bin/orch job run' || true); [ "${jr:-0}" -gt 0 ] && { echo "  local 'orch job run' processes: $jr"; busy=1; }
  rw=$(pgrep -fc 'Runner.Worker' || true); [ "${rw:-0}" -gt 0 ] && { echo "  GitHub Actions jobs running on local runners: $rw"; busy=1; }
  if [ $busy = 0 ]; then echo "IDLE"; exit 0; else echo "BUSY"; exit 10; fi ;;

dbbackup)
  need_user factory
  cd $FH/factory && orch db-backup weekly-compact --db "$DB" ;;

stop-services)
  need_user factory
  rc=0
  $DEPLOY/self-heal.sh stop || rc=1
  $DEPLOY/poller-service.sh stop || rc=1
  $DEPLOY/waiter-service.sh claude-bot stop || rc=1
  $DEPLOY/waiter-service.sh codex-bot stop || rc=1
  $DEPLOY/linear-webhook-service.sh stop || rc=1
  exit $rc ;;

start-services)
  need_user factory
  rc=0
  $DEPLOY/self-heal.sh start || rc=1
  $DEPLOY/poller-service.sh start || rc=1
  $DEPLOY/waiter-service.sh claude-bot start || rc=1
  $DEPLOY/waiter-service.sh codex-bot start || rc=1
  $DEPLOY/linear-webhook-service.sh start || echo "webhook start returned nonzero (tunnel issue is known; listener checked below)"
  sleep 5
  for s in "self-heal.sh" "poller-service.sh" "waiter-service.sh claude-bot" "waiter-service.sh codex-bot"; do
    if $DEPLOY/$s status >/dev/null 2>&1; then echo "up: $s"; else echo "DOWN: $s"; rc=1; fi
  done
  echo "webhook: $($DEPLOY/linear-webhook-service.sh status 2>&1 | tr '\n' ' ')"
  exit $rc ;;

pidns)
  need_user factory
  f=$FH/.config/factory/host-pidns
  cur=$(readlink /proc/self/ns/pid); rec=$(cat "$f" 2>/dev/null || true)
  depth=$(awk '/^NSpid:/ { print NF - 1 }' /proc/self/status)
  if [ "${depth:-0}" -gt 1 ]; then echo "not in host pid namespace (NSpid depth $depth); left $f alone"; exit 1; fi
  if [ "$cur" = "$rec" ]; then echo "host-pidns unchanged ($cur)"
  else cp -p "$f" "$f.stale-$(date +%Y%m%d-%H%M)" 2>/dev/null; printf '%s\n' "$cur" > "$f"; echo "host-pidns updated: $rec -> $cur (old kept as .stale copy)"; fi ;;

summary)
  need_user factory
  printf '%s\n' "$(printf '%s' "${1:-}" | base64 -d)" > "$STATE/maint-weekly-last.txt" && echo "wrote $STATE/maint-weekly-last.txt" ;;

*) echo "unknown step: $step"; exit 2 ;;
esac
