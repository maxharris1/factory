from __future__ import annotations

import re
from dataclasses import dataclass

MIN_AVAILABLE_BYTES = 8 * 1024**3
MAX_PSI_SOME_AVG10 = 10.0
MEMORY_WAIT = "memory-wait"
HOLD_SECONDS = 180.0
READ_TIMEOUT_SECONDS = 10.0
_GIB = 1024**3
_COUNT = re.compile(r"[0-9]{1,20}")
_PAGE_SIZE = re.compile(r"\(page size of ([0-9]{1,20}) bytes\)")
_AVAILABLE_PAGES = ("Pages free:", "Pages inactive:", "Pages speculative:")


@dataclass(frozen=True)
class MemoryReading:
    """One device's memory, in bytes; None where its source was missing or unreadable."""

    available: int | None
    total: int | None = None
    psi_avg10: float | None = None
    missing: tuple[str, ...] = ()


def linux_reading(meminfo: str | None, pressure: str | None) -> MemoryReading:
    return MemoryReading(
        available=_meminfo_bytes(meminfo, "MemAvailable:"),
        total=_meminfo_bytes(meminfo, "MemTotal:"),
        psi_avg10=_some_avg10(pressure),
        missing=_missing(("/proc/meminfo", meminfo), ("/proc/pressure/memory", pressure)),
    )


def darwin_reading(memsize: str | None, vm_stat: str | None) -> MemoryReading:
    """`sysctl -n hw.memsize` and `vm_stat` output; available is free + inactive + speculative pages."""
    return MemoryReading(
        available=_vm_stat_available(vm_stat),
        total=_count((memsize or "").strip()),
        missing=_missing(("sysctl -n hw.memsize", memsize), ("vm_stat", vm_stat)),
    )


def over_limit(reading: MemoryReading) -> str | None:
    available = reading.available
    if available is not None and available < MIN_AVAILABLE_BYTES:
        of = f" of {reading.total / _GIB:.1f} GiB" if reading.total else ""
        return (
            f"{MEMORY_WAIT}: available {available / _GIB:.1f} GiB{of}"
            f" < {MIN_AVAILABLE_BYTES // _GIB} GiB"
        )
    avg10 = reading.psi_avg10
    if avg10 is not None and avg10 > MAX_PSI_SOME_AVG10:
        return f"{MEMORY_WAIT}: PSI some avg10 {avg10:g} > {MAX_PSI_SOME_AVG10:g}"
    return None


def _missing(*sources: tuple[str, str | None]) -> tuple[str, ...]:
    return tuple(name for name, text in sources if text is None)


def _count(text: str) -> int | None:
    return int(text) if _COUNT.fullmatch(text) else None


def _meminfo_bytes(meminfo: str | None, key: str) -> int | None:
    for line in (meminfo or "").splitlines():
        fields = line.split()
        if fields[:1] == [key] and len(fields) > 1:
            kib = _count(fields[1])
            return None if kib is None else kib * 1024
    return None


def _vm_stat_available(vm_stat: str | None) -> int | None:
    lines = (vm_stat or "").splitlines()
    page_size = _PAGE_SIZE.search(lines[0]) if lines else None
    if page_size is None:
        return None
    pages: dict[str, int] = {}
    for line in lines[1:]:
        label, _, value = line.partition(":")
        if (count := _count(value.strip().removesuffix("."))) is not None:
            pages[f"{label}:"] = count
    try:
        return sum(pages[label] for label in _AVAILABLE_PAGES) * int(page_size.group(1))
    except KeyError:
        return None


def _some_avg10(pressure: str | None) -> float | None:
    for line in (pressure or "").splitlines():
        fields = line.split()
        if fields[:1] == ["some"]:
            values = dict(field.split("=", 1) for field in fields[1:] if "=" in field)
            try:
                return float(values["avg10"])
            except (KeyError, ValueError):
                return None
    return None
