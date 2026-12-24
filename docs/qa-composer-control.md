# Disposable browser control via the Grok cloud composer

Use this operator branch only for an independently authorized second control
after a failed direct CLI attempt. The host worker is unchanged. Do not run
the direct launcher again. Keep the first reservation on disk in its original
location. Never clear either reservation.

Use the previously reviewed published branch cursor-control-receipts at
9845b22cf4d7300cb8c10e3818019da7cfaa81f5 as the clean working directory.
Set the kit path to a separate checkout of this operator branch. The pinned
CLI, profile and cloud login must match the earlier control.

Build a fresh private [monitor-only preflight](qa-cursor-subscription.md)
for the fixed Grok 4.7 model. No secrets go in the input. Use the same
account, checkout, and reviewed settings as the earlier control. Verify
current headroom, account identity, overage protection, prepaid credit
protection and automatic top-up protection. Never refresh a stale timestamp
without collecting the underlying facts again.

The following check runs the local preflight and opens the cloud composer.
It cannot send a message, paste a task or press Return.

```sh
python3 -IB "$kit/scripts/qa_composer_control.py" check "$binary" "$profile" "$grok_home" < "$private/plan.json"
```

Stop unless the result is composer-visible. Reconcile the first attempt
against the same account's hosted history and billing, confirm no active
sessions and obtain separate approval for one new control. Only if all four
statements are true, add this object under the top-level authorized_control
field of a separate private copy of the fresh input.

```json
{
  "previous_reconciled_no_submission": true,
  "separate_owner_approval": true,
  "no_active_cloud_runs": true,
  "included_headroom_available": true
}
```

The operator must independently verify those statements. The launcher does
not have access to hosted billing or the owner's decision. A nonempty first
reply, changed account, stale input, pre-existing second reservation or
mismatched checkout blocks the operation.

Only after separate approval, run this command once.

```sh
python3 -IB "$kit/scripts/qa_composer_control.py" authorized-once "$binary" "$profile" "$grok_home" < "$private/authorized.json"
```

The tool requests only the published browser control. It stores a separate
reservation in ~/.factory-cursor-composer-once before the only Return key.
Even a local error may mean a remote run exists. Always reconcile against
same-account history and the exact remote run. Do not submit again. Confirm
terminal status, model, private browser evidence and final included billing
with zero extra charges and zero paid credit debit. Missing proof keeps
production disabled. A cloud link alone proves none of those outcomes.
