# Live QA for an ended run’s ask

This extends [the run footer plan](https://github.com/maxharris1/factory/pull/4781#issuecomment-7666195442)
for #4785, **ac-2** (the split ticket’s ac-1). Use the default dashboard QA boot
in `factory.md` and a fresh browser context. The lane handles sign-in and comments locally.
The [Inbox Acts journey](../../skills/factory/verify-factory/features/dashboard-inbox-acts.md)
uses #204 for this check after answering #202 from the inbox.

1. Open `/inbox-acts/`, click **Open the inbox**, select a waiting row and click
   **Sign in with GitHub**. Wait for the action buttons and confirm that
   `/api/session` reports `qa-approver`.
2. Open `/ticket.html#t=maxharris1%2Ffactory%23202` and select the finished
   **build** in the run strip. In `/tickets.json` the build’s `handoff` must match
   the `waiting-max` row’s `wait.comment_id` in `/status.json` (`9202`).
3. Compare every button under the thread in `#run-composer` with the row’s
   `actions` in order. For `answer`, `close`, `hand-off`, expect exactly **Answer**,
   **Close**, **Hand off**. Fail on any extra button, including **Open** or **Comment on the PR**.
4. Click **Answer**, type `Use SQLite.` and click **Send**. Check that one
   `POST /api/act` names ticket `202` and ask `9202` and returns 201. The footer
   must lose all buttons and read **Answered** with the local attribution
   **by qa-approver**. Check before reloading because the lane records comments
   without running the factory poller.
5. Repeat on `/ticket.html#t=maxharris1%2Ffactory%23204` for ask `9204` with
   `Cap at 60 seconds.` Return to `/inbox-acts/` and verify one new comment
   per ticket with the corresponding answer.

Run the browser scenario with Chrome on PATH and
`env -u ORCH_DB python3 -m pytest -q tests/test_dashboard_ticket_detail.py::test_ended_run_ask_in_signed_in_qa_lane`.
