"""This Factory's version, and the oldest one a repo's factory.md accepts.

min_factory_version in factory.md is a quoted "N.N" or "N.N.N". A Factory older
than that, or one that cannot read the value, stops working on the repo until it
is updated: the poller holds the repo (LivePollSource.version_faults) and no
queued job of it is claimed (lib/queue.py claim_order). Raise FACTORY_VERSION in
the release that adds a rule a shared repo may depend on.
"""

from __future__ import annotations

import re

FACTORY_VERSION = "1.0"
KEY = "min_factory_version"
_VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,2}", re.ASCII)


def _parts(value: str) -> tuple[int, ...]:
    numbers = tuple(int(part) for part in value.split("."))
    return (*numbers, 0, 0)[:3]


def version_fault(wanted: object, current: str = FACTORY_VERSION) -> str | None:
    """Why a factory.md asking for `wanted` may not be worked on here, else None."""
    if not isinstance(wanted, str) or _VERSION.fullmatch(wanted) is None:
        return f'{KEY} must be a quoted version such as "1.0"; this is Factory {current}'
    if _parts(wanted) > _parts(current):
        return f"repo needs Factory {wanted}, this is {current}: update"
    return None
