# Trial profiles for a Cursor and Claude comparison

A provider trial compares `cursor-cloud` with `claude-cloud`. A result only
says something about a model when the run proves which model ran. The
[profile module](../../lib/qa_trial_profiles.py) keeps four things apart: the
model, the effort, the runner and the browser environment. It never treats a
requested label or a provider default as proof of what ran. Its tests use
`CursorApiFake` and `ClaudeCloudRunner.build_launch_argv` offline. They
contact no account.

## Bind before launch

`bind_profile(request, capabilities, readiness)` runs before any launch. It
needs a capable `PairReadinessReport` from the trial readiness check that
names the provider. It reads capabilities only from a real reply shape:

- Cursor: `GET /v1/models` returns `{"items": [{"id": ...}]}`. The runner
  sends only `model.id`, so no variant parameter counts as an effort.
- Claude: the Models API returns `{"data": [{"id": ...}]}`. The CLI aliases
  `default`, `sonnet`, `opus`, `haiku` and `opusplan` are accepted without
  being listed.

| Requested model | `model_kind` |
| --- | --- |
| An advertised exact id | `pin` |
| An alias such as `auto` or `sonnet` | `alias` |
| None | `provider_default` |

An omitted effort is `omitted`. Neither runner can send an effort today, so
`lane_for` refuses a pinned effort. A refused binding has no profile, and
`lane_for` builds no lane from it.

## Qualify each attempt

`qualify_attempt` checks the attempt's receipts. A Cursor receipt is the
`env.id` from `GET /v1/agents/{id}`. A Claude receipt is the machine name from
`AgentInfo`. Both are stored as a 16-character fingerprint, never as the raw
id. Neither provider reply names the model that ran, so these receipts carry
no model. An `independent` receipt is evidence recorded apart from the
provider's own reply.

- `platform_attributed` is true when every receipt is fresh, names this
  attempt and provider, matches the bound environment and agrees with the
  others.
- `model_attributed` also needs a `pin` and one receipt that attests the
  same model and effort.
- A returned attempt always counts toward reliability, attributed or not.

The platform is the runner, never the model's vendor. A Gemini model run in
Cursor is a `cursor-cloud` result.

## Coverage report

`profile_report(outcomes)` takes the refused bindings and attempt verdicts of
one trial. It returns a `ProfileReport` with these fields:

- `comparison` is `model`, `platform` or `none`.
- `coverage` has one row for each provider. Each row counts
  `refused_before_launch`, `attempts`, `returned`, `platform_attributed` and
  `model_attributed`.
- `refusals` lists each distinct refusal once.

| `comparison` | When |
| --- | --- |
| `model` | Both providers have attempts, and every attempt is model-attributed. |
| `platform` | Both providers have attempts, and every attempt is platform-attributed, but at least one is not model-attributed. |
| `none` | A provider has no attempt, or there is any refusal or unreadable outcome. |

The report rebuilds each refusal from a closed template. A refusal names
only a known code, an allowed field (any other becomes `unknown_field`) and a
trial provider (any other becomes `unknown_provider`). It never repeats a
requested model, an account id, a raw environment id, an agent URL, a local
path or a reply payload.

| Code | Stage | Meaning |
| --- | --- | --- |
| `invalid_provider` | bind | The provider is not in the trial. |
| `invalid_field` | bind, qualify, report | A field, the capabilities or an outcome is malformed. |
| `readiness_not_capable` | bind | Trial readiness did not pass for this provider. |
| `unsupported_model` | bind | The model is neither advertised nor an alias. |
| `unsupported_effort` | bind | The effort is not advertised for a pinned model. |
| `receipt_missing` | qualify | The attempt has no receipt. |
| `receipt_swapped` | qualify | A receipt names another attempt or provider. |
| `receipt_stale` | qualify | A receipt is from before launch, after now or older than the age limit. |
| `receipt_contradictory` | qualify | Receipts disagree, or a receipt model differs from the pin. |
| `environment_mismatch` | qualify | The receipt environment differs from the bound one. |

## Platform comparison without a model comparison

A report says `platform` when both runners and environments are proven but a
model is not. In that case, compare Cursor with Claude as platforms only.
Never credit or blame a model. This happens when any arm has one of these:

- **A provider default.** The request named no model, so the provider chose
  one.
- **An unresolved alias.** The request named `auto`, `sonnet` or another
  alias that the provider resolves at run time.
- **A provider receipt with no model.** Cursor's agent body and Claude's
  `AgentInfo` name the environment but not the model.
- **A missing independent receipt.** A pin was sent, but no independent
  receipt confirms that model and effort ran.

A platform comparison still needs an attempt from each provider with no
refusal. A refusal or a missing arm gives `none`.
