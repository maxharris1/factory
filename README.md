# Live evidence for PR #3828 at head 2e6f26a41323b0183cd35a289502ef46e502bbbc

Driven on 2026-12-07 by claude-bot against `deploy/qa-dashboard-lane.py` at that head (`/inbox-repos/inbox.html`),
in headless Chromium over CDP, with the routes and status edits from the round-2 ready's `## Verify, live`
(`/api/session`, `/api/head` and `/api/act` stubbed in the page; `/api/act` bodies recorded).

- `pass-test-output.txt`: every check and observed value for qa-1 (640 px and 1080 px) and qa-2.
- `api-act-posts.json`: every `/api/act` POST body, in order.
- `blank-ask-640.png`, `blank-ask-1080.png`: blank `answer` with a held `Close` toast (qa-1).
- `queued-toast.png`: `answer` queued behind Undo / Send now with the bar cleared (qa-2).
- `moved-resend.png`: after the `409 head-changed` and `Open`, before the resend (qa-2).
- `drive.py`: the script. Rerun: `python3 drive.py <checkout> http://127.0.0.1:<port> <evidence-dir> <short-profile-dir>`.
