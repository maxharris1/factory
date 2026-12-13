# Deployment

Serialize `self_deploy` passes with `self-deploy.lock` and hold `deploy_lock`
while changing the checkout. Refuse to update unless on `main` at an
ancestor of `origin/main`. Stop on an unfinished Git operation, staged
changes, edits outside `KEPT` or local paths upstream would overwrite.

Back up local edits to files in `KEPT` and compute three-way merges before
touching the tree. On conflict, leave the checkout unchanged and mark the
device `held`.
If `git merge --ff-only` or reapplying local edits fails, restore the old
HEAD and backups so services never restart on a partial update.

Keep `webhook.env` and `orch-poll.env` isolated in the poller launcher.
Never log their contents or pass their secrets to dashboard pushes,
`factory-dash` or QA children. Allowlist child environment variables.

Make service `start`, `ensure` and `restart` idempotent. Serialize service
operations with `flock` where available and respect the single-poller lock
even when the PID is invisible. An `ensure` must honor a deliberate stop.
