from __future__ import annotations

import json
from dataclasses import asdict

from lib.dashboard_evals import KEEP, METRIC_KEYS, ROLLUP_SCHEMA, UNRECORDED
from lib.dashboard_pages.common import _chip, _e, _panel, _span
from lib.dashboard_pages.report import EVAL_ROWS, KINDS, EvalRow, Kind, _format, _half_up, _value
from lib.dashboard_static import read_asset

CSS = read_asset("css/evals.css")

TITLE = "Weekly evals"
NO_DIR = "No evals dir on this host."
NO_SNAPSHOTS = "No weekly evals yet. The Monday report writes the first."


def _cell(row: EvalRow, weeks: list[dict], i: int) -> str:
    kind = KINDS[row.kind]
    now, before = _value(row, weeks, i), _value(row, weeks, i + 1)
    shown = None if now is None else _half_up(now * kind.scale, kind.digits)
    text = "n/a" if shown is None else _format(kind, shown, kind.suffix, False)
    delta = None if now is None or before is None else _half_up((now - before) * kind.scale, kind.digits)
    if delta is None:
        return f'<td>{_span("ev-v", text)} {_chip("n/a")}</td>'
    tone = "muted" if not delta else "ok" if (delta > 0) == (row.better == "up") else "bad"
    return f'<td>{_span("ev-v", text)} {_chip(_format(kind, delta, kind.delta_suffix, True), tone)}</td>'


def _evals(snapshot: dict) -> str:
    bundle = snapshot.get("evals") or {"state": "no dir", "weeks": [], "skipped": 0}
    weeks, skipped = bundle["weeks"], bundle["skipped"]
    if bundle["state"] == "no dir":
        inner = f'<p class="empty">{NO_DIR}</p>'
    elif bundle["state"] != "ok" or not weeks:
        inner = f'<p class="empty">{NO_SNAPSHOTS}</p>'
    else:
        head = "".join(f'<th scope="col">{_e(week["week"])}</th>' for week in weeks)
        rows = "".join(
            f'<tr><th scope="row">{_e(row.label)}</th>{"".join(_cell(row, weeks, i) for i in range(len(weeks)))}</tr>'
            for row in EVAL_ROWS
        )
        inner = (f'<div class="ev-scroll"><table class="ev-table"><thead><tr><th>metric</th>{head}</tr></thead>'
                 f"<tbody>{rows}</tbody></table></div>")
    if skipped:
        inner += f'<p class="ev-skipped">{skipped} report{"" if skipped == 1 else "s"} skipped.</p>'
    count = f'{len(weeks)} week{"" if len(weeks) == 1 else "s"}' if weeks else None
    return _panel("evals", TITLE, inner, count=count)


SCRIPT = read_asset("js/evals.js").replace("__EVALS__", json.dumps(
    {"rows": [asdict(row) for row in EVAL_ROWS], "kinds": {name: asdict(kind) for name, kind in KINDS.items()},
     "texts": {"title": TITLE, "no_dir": NO_DIR, "no_snapshots": NO_SNAPSHOTS},
     "keep": KEEP, "metric_keys": METRIC_KEYS, "unrecorded": UNRECORDED, "rollups": ROLLUP_SCHEMA},
    separators=(",", ":"),
))
