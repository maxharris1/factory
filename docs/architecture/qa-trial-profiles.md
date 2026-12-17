# Trial profiles for a Cursor and Claude comparison

A provider trial compares `cursor-cloud` with `claude-cloud`. A result only
says something about a model when the run proves which model ran. The
[profile module](../../lib/qa_trial_profiles.py) keeps four things apart: the
model, the effort, the runner and the browser environment. It never treats a
requested label or a provider default as proof of what ran. Its tests use
`CursorApiFake` and `ClaudeCloudRunner.build_launch_argv` offline. They
contact no account.

## Bind before launch

Freeze each provider's model list at readiness. Read Cursor's `items[]` with
`cursor_capabilities` and Anthropic's `data[]` with `claude_capabilities`.
Use `expressible_profiles(capabilities)` privately to list exact
`(model, effort)` pairs. For a saved request, `classify_profile` returns
`exact`, `unsupported` or `unknown` and any refusal. Only
`bind_profile(request, capabilities, readiness)` builds a profile. It still
requires a capable `PairReadinessReport` naming the provider. The separate
spend checks still apply. A refusal leaves no profile for `lane_for`.

| Request | Classification | Binding |
| --- | --- | --- |
| Listed model ID, effort omitted | `exact` | Model pin only, `effort_kind=omitted` |
| Listed Cursor ID and complete advertised variant | `exact` | Both pins |
| Alias or provider default, effort omitted | `unknown` | Platform only, `alias` or `provider_default` |
| Alias or provider default with effort | `unknown` | Refuse |
| Claude effort or Cursor effort without a variants list | `unknown` | Refuse |
| Unlisted model, malformed key or combination absent from a variants list | `unsupported` | Refuse |

Cursor aliases include advertised `auto` and alternate IDs in `aliases`.
Claude accepts `default`, `sonnet`, `opus`, `haiku` and `opusplan` as aliases.

### Cursor variants

The [Cloud Agents API](https://cursor.com/docs/cloud-agent/api/endpoints#list-models)
lists parameter options in `items[].parameters` and concrete combinations in
`items[].variants[].params`. Save one complete nonempty combination as
`id=value[,id=value]`, sorted by ID with each ID used once. The trial calls
this key `effort`. It never infers reasoning effort from a name, combines
options across variants or fills in defaults. An empty parameter list gives
no effort pin.

For example, an explicit `fast=true` on `composer-2` sends
`{"id":"composer-2","params":[{"id":"fast","value":"true"}]}` as
`model` in [POST /v1/agents](https://cursor.com/docs/cloud-agent/api/endpoints#create-an-agent),
even when that variant is the default. Omitting effort sends just the ID.
The [loopback test](../../tests/test_qa_trial_profiles.py) verifies serialization.
Only the trial's own frozen `GET /v1/models` reply can establish availability.

### Claude cloud launches

The [CLI reference](https://code.claude.com/docs/en/cli-reference) scopes
`--effort` to the current session. The [cloud launch guide](https://code.claude.com/docs/en/claude-code-on-the-web#start-a-cloud-session-from-your-terminal)
does not establish that the flag or a local environment setting reaches a
new `--cloud` session. Enabling effort requires vendor documentation for
that launch, a documented execution receipt reporting the applied effort
and a fake CLI test proving that the launch arguments carry it.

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
- `profile_attributed` requires both explicit pins on one matching
  `independent` receipt. A request echo earns no credit, even if the
  provider returns the requested parameters.
- A returned attempt always counts toward reliability, attributed or not.

The platform is the runner, never the model's vendor. A Gemini model run in
Cursor is a `cursor-cloud` result.

## Coverage report

`profile_report(outcomes)` takes the refused bindings and attempt verdicts of
one trial. It returns a `ProfileReport` with these fields:

- `comparison` is `profile`, `model`, `platform` or `none`.
- `coverage` has one row for each provider. Each row counts
  `refused_before_launch`, `attempts`, `returned`, `platform_attributed`,
  `model_attributed` and `profile_attributed`.
- `refusals` lists each distinct refusal once.

| `comparison` | When |
| --- | --- |
| `profile` | Every attempt on both providers confirms both pins. Claude cannot currently bind an effort, so this label is only exercised with synthetic verdicts. |
| `model` | Every attempt on both providers confirms the model and at least one omitted effort. |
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
| `unsupported_effort` | bind | The variant key is invalid or absent from the model's list. |
| `unknown_effort` | bind | The model, catalog or transport cannot confirm the requested variant. |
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
