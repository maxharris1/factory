# Gemini stop check: host readiness runbook

[`scripts/qa_gemini_stop_check.py`](../../scripts/qa_gemini_stop_check.py)
tests whether a host can stop a disposable Gemini trial worker's whole
process group before any hosted model call. It drives
`GeminiTrialRunner` with the real `LocalProcessTransport` and a local
stand-in client. It never runs the Gemini CLI or makes a network call. It
checks host compatibility, not model quality. See
[`qa-gemini-trial.md`](qa-gemini-trial.md) for the trial arm itself.

## Run it under the candidate supervisor

Run the check from the same process tree that will run the worker: the
same service unit, container entrypoint or job runner, on the same host
and image. Do not run it from an interactive shell and reuse the result
for a different parent.

```
python3 scripts/qa_gemini_stop_check.py --run          # one line
python3 scripts/qa_gemini_stop_check.py --run --json   # full result
python3 scripts/qa_gemini_stop_check.py --run --json --app   # app-serving shape
```

`--run` is required. The check makes its own fresh scratch under `TMPDIR`
and removes it afterward. It gives the child process only `PATH`, `HOME`
and `TMPDIR`, so provider keys in the caller's environment never reach the
stand-in. It runs three cases:

| Case | What it proves |
| --- | --- |
| `lifecycle` | A worker that exits on its own is collected as `completed` |
| `group-stop` | `stop` ends the leader and its grandchild, and `confirm_gone` sees the group disappear within `kill_grace_seconds` |
| `replay` | A second runner adopts the running attempt without a second launch. The original runner then stops the group the same way as `group-stop` |

`confirm_gone` requires the process group to be gone. A dead leader alone
does not prove that. The grandchild in the stop cases is orphaned when the
leader dies. If nothing reaps it before the grace period ends, the group
still holds a zombie and both stop cases fail closed with
`shutdown-unknown`.

## One proof per invocation shape

A proof covers one worker invocation shape. An app-serving lane sets
`QA_ORIGIN`, so it needs a proof from `--app`. A lane without an app needs
a proof from a run without `--app`. With `--app` the stand-in gets a fixed
loopback `QA_ORIGIN` that nothing listens on, and the check still makes no
socket call. The origin value never appears in the output. Only the presence
of the key changes `profile.digest`.

Both consumers, the worker's `teardown_refusal` and the hosted pair's
`teardown_refusals`, compare `profile` with `stop_profile` of the lane's real
invocation. A proof for the other shape is refused as
`teardown-proof-mismatch`. Both also refuse any result that is not `ready`,
with every case `pass` and every `descendants` entry `none`. Run the check
once for each shape you will launch.

## Read the result

Exit 0 with `status: ready` means all three cases passed and isolation was
proven. Exit 1 with `status: refused` gives a `reason`:

- `shutdown-unknown`: a case did not pass. `descendants` says what was left
  in the group: `exited-unreaped` (a zombie nobody reaped), `live` (a
  process still running), `unobservable` (`/proc` could not be read) or
  `none`. `not-run` in every case means the check could not start, for
  example because `TMPDIR` does not exist.
- `isolation-unproven`: the cases passed, but the stand-in saw an
  environment key outside the worker allowlist, or a socket call.

Passing example, from a supervisor that reaps promptly:

```
gemini-stop ready schema=2 lifecycle=pass group-stop=pass replay=pass
```

Refused example, from a supervisor that reaps only after the check exits:

```
gemini-stop refused shutdown-unknown schema=2 lifecycle=pass group-stop=shutdown-unknown replay=shutdown-unknown
```

With `--json`, that refusal also reports these fields:

```json
{
  "check": "gemini-stop", "schema_version": 2, "status": "refused", "reason": "shutdown-unknown",
  "cases": {"lifecycle": "pass", "group-stop": "shutdown-unknown", "replay": "shutdown-unknown"},
  "descendants": {"lifecycle": "none", "group-stop": "exited-unreaped", "replay": "exited-unreaped"},
  "isolation": {"scratch": "fresh", "client": "local-stand-in", "worker_env": "allowlisted", "network": "none-observed"},
  "unobservable": ["gemini-cli", "hosted-model", "non-python-network", "supervisor-identity"]
}
```

The JSON also has `profile` and `runtime`. Each holds a few plain fields
and a `digest`. The output never contains paths, host names, user names or
environment values.

## When to invalidate a result

A result holds only for the supervisor, host and code it ran on. Run the
check again and discard the old result when any of these changes:

- The supervisor, service unit, container entrypoint or init process.
  `supervisor-identity` is in `unobservable`, so the check cannot detect
  this. The operator must record which supervisor ran the check.
- `runtime.digest`: the Python version, OS, machine or kernel.
- `profile.digest`: the transport, `kill_grace_seconds`, the client's
  argument shape or the environment keys the worker receives, including
  whether `QA_ORIGIN` is set.
- The worker environment allowlist (`ENV_ALLOWLIST` in
  `lib/qa_runners/gemini_trial.py`). Adding an allowlisted key that neither
  shape sets leaves both digests unchanged.
- `schema_version`.

After any of these changes, run both shapes again. `profile` comes from
`stop_profile` in `lib/qa_runners/gemini_trial.py`, the same function the
consumers use.
`tests/test_qa_gemini_stop_check.py::test_stop_profile_contract_is_pinned`
pins the allowlist, the argument shape, `kill_grace_seconds`, the transport
and both digests, and fails when any of them changes.

Treat a `ready` from any other parent as no result. A `refused` result
stands until a fresh run under the same supervisor passes.

## Remedy a missing reaper

`exited-unreaped` means the worker's parent supervisor does not reap
orphans promptly. In the disposable environment only, run the check and
the worker under an init that reaps, then run the check again:

- In a container, start it with the runtime's init option (for example
  `docker run --init`), or use `tini` or `dumb-init` as the entrypoint.
- Under a supervisor that is not PID 1, run the worker through a
  subreaper, for example `tini -s --`.

Do not raise `kill_grace_seconds`, relax `confirm_gone` or edit an attempt
record to get a `ready`. Those changes hide the leak instead of fixing it.
`live` means a process survived the group stop. Find out what kept it
running before you run the check again. For a `shutdown-unknown` attempt
record left by a real run, follow
[Escalating `shutdown-unknown`](qa-gemini-trial.md#escalating-shutdown-unknown).

## Determinism across parent supervisors

[`tests/test_qa_gemini_stop_check.py`](../../tests/test_qa_gemini_stop_check.py)
runs every end-to-end case under its own Linux child subreaper. That
supervisor reaps either promptly or only after the check exits. Orphans
reparent to it and not to whatever runs pytest, so the expected result does
not depend on the CI runner, a container init or pytest's own reaper.
`test_result_ignores_parent_supervisor` nests that supervisor under a
prompt parent and under a delayed parent and expects the same result from
both.

## What a ready result does not grant

A `ready` result shows only that this host can stop the trial worker's
process group. It confers no launch, routing or spending authority. It does
not register the Gemini runner, enroll a lane, enable a provider or permit
a hosted model call. Those need their own approvals, as
[`qa-gemini-trial.md`](qa-gemini-trial.md) describes. The check cannot see
the real Gemini CLI, the hosted model, network use outside Python, or the
supervisor's identity.
