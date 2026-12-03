"""Pure token-to-USD fallback pricing for harness telemetry and weekly evals.

Zero I/O, zero network, zero subprocess imports so read-only reporting modules
(like lib.eval_report) can compute effective job spend without pulling in runtime
dependencies.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import dataclass

# Per-1M-token fallback pricing (input, cached_read, cache_write, output) in USD
# when a harness CLI reports token counts without a reported total_cost_usd.
# Defaults reflect standard frontier-model API list rates.
DEFAULT_PRICING: dict[str, tuple[float, float, float, float]] = {
    "claude": (3.00, 0.30, 3.75, 15.00),
    "codex": (2.50, 0.25, 2.50, 10.00),
    "cursor": (3.00, 0.30, 3.75, 15.00),
    "gemini": (1.25, 0.3125, 1.25, 10.00),
}


def estimate_cost_usd(
    harness: str,
    *,
    tokens_in: int,
    tokens_cached: int,
    tokens_out: int,
    tokens_cache_write: int = 0,
    pricing: Mapping[str, tuple[float, float, float, float]] | None = None,
) -> float | None:
    """Estimate USD cost from token counts when a harness does not report cost_usd.

    `tokens_in` includes `tokens_cached` and `tokens_cache_write` (matching Summary's
    convention); uncached input is clamped at >= 0. Returns None if no tokens were
    recorded or the harness has no pricing entry.
    """
    rates = (pricing or DEFAULT_PRICING).get(harness)
    if rates is None:
        return None
    if tokens_in <= 0 and tokens_cached <= 0 and tokens_out <= 0 and tokens_cache_write <= 0:
        return None
    in_rate, cached_rate, write_rate, out_rate = rates
    cached = max(0, tokens_cached)
    cache_write = max(0, tokens_cache_write)
    uncached = max(0, tokens_in - cached - cache_write)
    out = max(0, tokens_out)
    try:
        cost = (
            uncached * in_rate
            + cached * cached_rate
            + cache_write * write_rate
            + out * out_rate
        ) / 1_000_000.0
    except OverflowError:
        return None
    return reported_cost(round(cost, 6))


def reported_cost(cost_usd: object) -> float | None:
    if (
        isinstance(cost_usd, (int, float))
        and not isinstance(cost_usd, bool)
        and 0 <= cost_usd <= sys.float_info.max
    ):
        return float(cost_usd)
    return None


@dataclass(frozen=True)
class CostResolution:
    cost_usd: float | None
    estimated: bool

    @property
    def reported_usd(self) -> float | None:
        return None if self.estimated else self.cost_usd

    @property
    def flag(self) -> int | None:
        return None if self.cost_usd is None else int(self.estimated)


def tokens_known(
    tokens_unknown: int | None,
    *,
    tokens_in: int,
    tokens_cached: int,
    tokens_out: int,
    tokens_cache_write: int = 0,
) -> bool:
    """Legacy rows without a usage flag need a positive count to establish usage."""
    if tokens_unknown is not None:
        return tokens_unknown == 0
    return max(tokens_in, tokens_cached, tokens_out, tokens_cache_write) > 0


def resolve_cost(
    harness: str,
    cost_usd: float | None,
    *,
    cost_estimated: int | None = None,
    tokens_unknown: int | None = None,
    tokens_in: int,
    tokens_cached: int,
    tokens_out: int,
    tokens_cache_write: int = 0,
    pricing: Mapping[str, tuple[float, float, float, float]] | None = None,
) -> CostResolution:
    """Preserve a stored amount's provenance, using current rates only as a fallback."""
    stored = reported_cost(cost_usd)
    if stored is not None:
        return CostResolution(stored, cost_estimated == 1)
    counts = dict(
        tokens_in=tokens_in,
        tokens_cached=tokens_cached,
        tokens_out=tokens_out,
        tokens_cache_write=tokens_cache_write,
    )
    if not tokens_known(tokens_unknown, **counts):
        return CostResolution(None, False)
    estimate = estimate_cost_usd(harness, pricing=pricing, **counts)
    return CostResolution(estimate, estimate is not None)


def effective_cost_usd(
    harness: str,
    cost_usd: float | None,
    *,
    tokens_in: int,
    tokens_cached: int,
    tokens_out: int,
    tokens_cache_write: int = 0,
    pricing: Mapping[str, tuple[float, float, float, float]] | None = None,
) -> float | None:
    """Reported CLI cost when present and valid, else estimated cost from token pricing."""
    return resolve_cost(
        harness,
        cost_usd,
        tokens_in=tokens_in,
        tokens_cached=tokens_cached,
        tokens_out=tokens_out,
        tokens_cache_write=tokens_cache_write,
        pricing=pricing,
    ).cost_usd
