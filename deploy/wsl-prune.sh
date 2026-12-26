#!/usr/bin/env bash
# WSL prune (issue #2284): free disk on the orch host's `/` with
# `orch prune run` (lib/wsl_prune.py), daily from a systemd user timer.
#
#   wsl-prune.sh [run] [--dry-run] [--only CLASS] [-v]
#                                  one pass; arguments go to `orch prune run`
#   wsl-prune.sh install-autostart install factory-wsl-prune.{service,timer}
#                                  and enable the timer (daily, 04:30
#                                  America/New_York, catching up a missed run)
#   wsl-prune.sh remove-autostart  disable the timer and remove both units
#
# Caps per class:
#   job-checkouts  `orch cleanup run --backlog` (#928): finished jobs past a
#                  6 h grace lose their checkout; logs and handoffs move to
#                  jobs-kept/<id>/, and jobs-kept/ keeps each bot's
#                  newest 15 archives, none older than 1 d; those that hold
#                  unpushed work stay 7 d, up to 50 and 3 GiB per bot, and
#                  each one dropped over that is named. Replay streams
#                  of finished jobs and orchestrator wakes past 14 d
#                  (ORCH_REPLAY_RETENTION_DAYS) go too, as `replay: <id>`;
#                  a queued, claimed or acked wake stays wake-active.
#   db-copies      unlabelled orch.db copies beside orch.db and the rolling
#                  backup: the newest 5 per directory and anything under 48 h
#                  stay, and nothing goes while the rolling backup is stale.
#   qa-scratch     QA lane scratch in /tmp untouched 72 h, 24 h while its
#                  root is over 20 GiB; .lock files, launches/ and entries
#                  whose lock is held stay.
#   npm            ~/.npm/_cacache while over 1 GiB; _npx/* untouched 7 d.
#   playwright     ~/.cache/ms-playwright builds untouched 7 d, except each
#                  browser's newest.
#   deno           ~/.cache/deno deps, gen and npm while together over 1 GiB.
#   docker         dangling images and build cache older than 168 h; never
#                  volumes or containers.
#   runner-work    GitHub runners' _work/* but _tool and _actions untouched
#                  24 h; a runner with a Runner.Worker under it stays.
#   bot-homes      over each bot's ssh login on the orch host, `orch prune
#                  device`: ~/factory-work/qa-claude/checkouts/*/* untouched
#                  72 h, repos/*.git untouched 14 d with no checkout of that
#                  repo left, each under the QA lock; never launches/; and
#                  the bot's npm, playwright and deno caches as above. A
#                  failed login fails the class; the other logins still run.
#
# Install the timer as the account that runs `orch wait orchestrator
# --autostart`, with the same ORCH_REPLAY_ROOT, so the wake replay homes are
# its own. Each bot account's waiter expires its own replays every 15 minutes
# (`orch cleanup run --bot`). The daily pass knows only its own account's
# waiter state dirs, so another bot account's replay stays unsafe-path at that
# account's own waiter home, cannot-scan behind a directory this account
# cannot traverse, and not-owner only at a home it recognizes and reaches
# that another account owns; each waits for that account's --bot pass.
#
# A pass holds wsl-prune.lock beside orch.db; one that finds it held prints
# so and ends with exit 75, which the service counts as success. Exit 1 when a
# class failed (the others still ran), 2 on a usage error. --dry-run deletes
# nothing. install-autostart needs a systemd user manager and otherwise
# exits 1 having written nothing.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHECKOUT="$(dirname "$HERE")"
SYSTEMCTL="${ORCH_SYSTEMCTL:-systemctl}"
UNIT_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
TIMER="factory-wsl-prune.timer"
UNITS=(factory-wsl-prune.service "$TIMER")
ORCH="${ORCH_BIN:-${HOME}/.local/bin/orch}"
if [[ ! -x "$ORCH" ]]; then
    ORCH="${CHECKOUT}/bin/orch"
fi
export PATH="${HOME}/.local/bin${PATH:+:${PATH}}:/usr/local/bin:/usr/bin:/bin"

have_systemd_user() {
    command -v "$SYSTEMCTL" >/dev/null 2>&1 && "$SYSTEMCTL" --user show-environment >/dev/null 2>&1
}

install_autostart() {
    local unit
    if ! have_systemd_user; then
        echo "wsl-prune: no systemd user manager ('${SYSTEMCTL} --user show-environment' failed); nothing installed" >&2
        exit 1
    fi
    mkdir -p "$UNIT_DIR"
    for unit in "${UNITS[@]}"; do
        sed "s|%h/factory/|${CHECKOUT}/|g" "${HERE}/${unit}" >"${UNIT_DIR}/${unit}"
    done
    "$SYSTEMCTL" --user daemon-reload
    "$SYSTEMCTL" --user enable --now "$TIMER"
    echo "wsl-prune autostart on: ${TIMER} runs '${HERE}/wsl-prune.sh run' daily at 04:30 America/New_York"
}

remove_autostart() {
    local unit
    if have_systemd_user; then
        "$SYSTEMCTL" --user disable --now "$TIMER" >/dev/null 2>&1 || true
    fi
    for unit in "${UNITS[@]}"; do
        rm -f "${UNIT_DIR}/${unit}"
    done
    if have_systemd_user; then
        "$SYSTEMCTL" --user daemon-reload
    fi
    echo "wsl-prune autostart off"
}

case "${1:-}" in
    install-autostart) install_autostart ;;
    remove-autostart) remove_autostart ;;
    run) shift && exec "$ORCH" prune run "$@" ;;
    *) exec "$ORCH" prune run "$@" ;;
esac
