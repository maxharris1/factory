"""Corroborate one private, reduced operator export. Never contact a provider."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_lane_audit import assess


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise ValueError()
        report = assess(args.evidence_root, json.loads(raw))
    except (ValueError, RecursionError, OSError):
        report = {"status": "BLOCKED", "remedies": ["supply valid private JSON up to 64 KiB"]}
    print(json.dumps(report))
    return 0 if report["status"] == "CORROBORATED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
