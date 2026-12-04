# Cursor Bot

Waiter runs `orch wait cursor-bot --autostart` (or manual `orch wait cursor-bot --db "$ORCH_DB"` -> `orch job run cursor-bot <id> --worktree -- cursor-agent -p 'Read $ORCH_JOB_BRIEF and follow it.'` -> `orch job done cursor-bot <id> --handoff <comment-id>|--failed`). See `bin/orch wait --help` and `bin/orch job --help` for flags, `ORCH_JOB_PROOF` enforcement, and exit code 75 requeue behavior.

For Linear-backed tickets, post `ready`, `verdict`, and `stuck` as PR issue comments (never inline PR reviews).
