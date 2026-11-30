#!/usr/bin/env python3
import importlib.util
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib import dashboard_cli  # noqa: E402
from lib.queue import JobRequest, SQLiteJobQueue  # noqa: E402

JOBS = (("1", "build", "claude"), ("2", "review", "codex"), ("3", "plan", "claude"))


def main() -> int:
    run = Path(os.environ.get("QA_LANE_DIR", "/tmp/factory-qa-lane")) / "run"
    port = int(os.environ.get("QA_LANE_PORT", "8787"))
    shutil.rmtree(run, ignore_errors=True)
    db, site, evals = run / "orch.db", run / "site", run / "evals"
    evals.mkdir(parents=True)
    queue = SQLiteJobQueue(db, clock=time.time)
    for ticket, action, recipient in JOBS:
        request = JobRequest(
            repo="maxharris1/factory", ticket_id=ticket, action=action,
            recipient=recipient, source_comment_id=f"qa-{ticket}", timeout_seconds=600,
        )
        queue.enqueue(request, dedupe_key=f"qa-lane-{ticket}")
    argv = ["snapshot", "--db", str(db), "--out", str(site), "--evals-dir", str(evals)]
    if dashboard_cli.main(argv) != 0:
        return 1
    spec = importlib.util.spec_from_file_location(
        "factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py"
    )
    http = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(http)
    server = http.make_server("127.0.0.1", port, site)
    print(f"ready: http://127.0.0.1:{server.server_address[1]}/", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
