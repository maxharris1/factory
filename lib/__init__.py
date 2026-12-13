"""Factory contracts. Later Phase 1 items import these modules.

- lib.factory_md: factory.md schema and orch check-config
- lib.orch_yml: orch.yml schema and job timeout
- lib.handoff: orch:v1 comments, labels, and the Aut0 no-label path
- lib.queue: durable jobs shared with owning bots
- lib.dispatcher: poll loop and transitions T1, T1P and T2 through T6
- lib.wait: blocking orch wait and the orch job helpers on lib.queue
- lib.orchestrate: orchestrate-project intake, questions, routing, and stops
- lib.pstack_pin: pinned pstack, install-skills, and the doctor canary
- lib.eval_report: weekly eval report from a local log directory or orch.db snapshot
"""

# Before any other lib module loads, so STARTED_SHA names the commit this process runs.
from lib import checkout_sha as _checkout_sha  # noqa: E402,F401
