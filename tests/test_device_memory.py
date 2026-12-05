import pytest

from lib.device_memory import (
    MAX_PSI_SOME_AVG10,
    MEMORY_WAIT,
    MIN_AVAILABLE_GIB,
    MemoryReading,
    darwin_reading,
    linux_reading,
    over_limit,
)

pytestmark = pytest.mark.device_memory

GIB_KB = 1024 * 1024


def meminfo(available_kb: int | str) -> str:
    return (
        "MemTotal:       67108864 kB\n"
        "MemFree:         1234567 kB\n"
        f"MemAvailable:   {available_kb} kB\n"
        "Buffers:          123456 kB\n"
    )


def pressure(some_avg10: float | str, full_avg10: float | str = "0.00") -> str:
    return (
        f"some avg10={some_avg10} avg60=0.00 avg300=0.09 total=1896645106\n"
        f"full avg10={full_avg10} avg60=0.00 avg300=0.05 total=1771352482\n"
    )


AMPLE = meminfo(16 * GIB_KB)
LOW = meminfo(8 * GIB_KB - 1)
CALM = pressure("0.00")
STORMY = pressure("10.01")


def test_the_limits_are_8_gib_available_and_psi_some_avg10_of_10() -> None:
    assert MIN_AVAILABLE_GIB == 8
    assert MAX_PSI_SOME_AVG10 == 10.0


@pytest.mark.parametrize(
    ("memory", "psi", "held"),
    [
        (meminfo(8 * GIB_KB - 1), CALM, True),
        (meminfo(8 * GIB_KB), CALM, False),
        (AMPLE, pressure("10.0"), False),
        (AMPLE, pressure("10.00"), False),
        (AMPLE, pressure("10.01"), True),
        (AMPLE, pressure("0.00", full_avg10="99.00"), False),
        (AMPLE, CALM, False),
    ],
)
def test_each_limit_holds_only_past_its_boundary(memory: str, psi: str, held: bool) -> None:
    assert (over_limit(linux_reading(memory, psi), MIN_AVAILABLE_GIB) is not None) is held


@pytest.mark.parametrize("psi", [None, "", "some avg10=abc avg60=0.00", "full avg10=50.00\n", "garbage"])
def test_a_missing_or_unparseable_pressure_file_never_cancels_low_memavailable(
    psi: str | None,
) -> None:
    reason = over_limit(linux_reading(LOW, psi), MIN_AVAILABLE_GIB)
    assert reason is not None and "available" in reason


UNREADABLE_MEMINFO = [
    None,
    "",
    "MemAvailable: lots kB\n",
    "MemAvailable: -5 kB\n",
    "MemAvailable: \u00b2 kB\n",
    f"MemAvailable: {'1' * 4301} kB\n",
    "MemTotal: 67108864 kB\nMemFree: 1 kB\n",
    "garbage",
]


@pytest.mark.parametrize("memory", UNREADABLE_MEMINFO)
def test_a_missing_or_unparseable_meminfo_passes_on_its_own(memory: str | None) -> None:
    assert over_limit(linux_reading(memory, CALM), MIN_AVAILABLE_GIB) is None


@pytest.mark.parametrize("memory", UNREADABLE_MEMINFO)
def test_high_psi_holds_even_when_meminfo_is_unreadable(memory: str | None) -> None:
    reason = over_limit(linux_reading(memory, STORMY), MIN_AVAILABLE_GIB)
    assert reason is not None and "PSI" in reason


def test_both_files_missing_passes() -> None:
    assert over_limit(linux_reading(None, None), MIN_AVAILABLE_GIB) is None


def test_both_over_gives_the_memavailable_reason() -> None:
    reason = over_limit(linux_reading(LOW, STORMY), MIN_AVAILABLE_GIB)
    assert reason is not None and "available" in reason and "PSI" not in reason


@pytest.mark.parametrize(("memory", "psi"), [(LOW, CALM), (AMPLE, STORMY), (LOW, STORMY), (LOW, None)])
def test_every_reason_starts_with_memory_wait(memory: str, psi: str | None) -> None:
    reason = over_limit(linux_reading(memory, psi), MIN_AVAILABLE_GIB)
    assert reason is not None and reason.startswith(MEMORY_WAIT)
    assert MEMORY_WAIT == "memory-wait"


VM_STAT_16K = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               21012.
Pages active:                            401554.
Pages inactive:                          389727.
Pages speculative:                         9261.
Pages throttled:                              0.
Pages wired down:                        150000.
Pages purgeable:                          12345.
"Translation faults":                 123456789.
Pages copy-on-write:                    1234567.
Pages occupied by compressor:            200000.
"""
VM_STAT_4K = """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free:                              1000000.
Pages active:                             500000.
Pages inactive:                          1097152.
Pages speculative:                             0.
Pages wired down:                         300000.
"""
MEMSIZE_16G = "17179869184\n"


def test_a_mac_reading_counts_free_inactive_and_speculative_pages_at_the_header_page_size() -> None:
    assert darwin_reading(MEMSIZE_16G, VM_STAT_16K) == MemoryReading(
        available=(21012 + 389727 + 9261) * 16384, total=17179869184
    )
    assert darwin_reading("34359738368", VM_STAT_4K).available == (1000000 + 1097152) * 4096 == 8 * 1024**3


def test_a_mac_under_8_gib_available_is_held_with_its_total() -> None:
    assert over_limit(darwin_reading(MEMSIZE_16G, VM_STAT_16K), MIN_AVAILABLE_GIB) == "memory-wait: available 6.4 GiB of 16.0 GiB < 8 GiB"
    assert over_limit(darwin_reading("34359738368", VM_STAT_4K), MIN_AVAILABLE_GIB) is None


UNREADABLE_VM_STAT = [
    None,
    "",
    "garbage",
    VM_STAT_16K.replace("(page size of 16384 bytes)", "(page size unknown)"),
    VM_STAT_16K.replace("Pages inactive:                          389727.\n", ""),
    VM_STAT_16K.replace("21012.", "lots."),
    VM_STAT_16K.replace("21012.", "²."),
    VM_STAT_16K.replace("21012.", f"{'1' * 4301}."),
    VM_STAT_16K.splitlines()[0],
]


@pytest.mark.parametrize("vm_stat", UNREADABLE_VM_STAT)
def test_an_unreadable_vm_stat_gives_no_available_and_fails_open(vm_stat: str | None) -> None:
    reading = darwin_reading(MEMSIZE_16G, vm_stat)
    assert reading.available is None and reading.total == 17179869184
    assert over_limit(reading, MIN_AVAILABLE_GIB) is None


@pytest.mark.parametrize("memsize", [None, "", "16G", "-1", "²", "1" * 4301])
def test_an_unreadable_memsize_drops_only_the_total(memsize: str | None) -> None:
    reading = darwin_reading(memsize, VM_STAT_16K)
    assert reading.total is None
    assert over_limit(reading, MIN_AVAILABLE_GIB) == "memory-wait: available 6.4 GiB < 8 GiB"


def test_a_mac_reading_names_each_failed_tool_and_never_asks_for_psi() -> None:
    assert darwin_reading(MEMSIZE_16G, VM_STAT_16K).missing == ()
    assert darwin_reading(None, VM_STAT_16K).missing == ("sysctl -n hw.memsize",)
    assert darwin_reading(None, None).missing == ("sysctl -n hw.memsize", "vm_stat")


def test_a_linux_reading_names_each_missing_proc_file() -> None:
    assert linux_reading(AMPLE, CALM).missing == ()
    assert linux_reading(None, None).missing == ("/proc/meminfo", "/proc/pressure/memory")
    assert linux_reading(AMPLE, None).missing == ("/proc/pressure/memory",)


BOX2 = linux_reading("MemTotal:       16357785 kB\nMemAvailable:    6081740 kB\n", CALM)


def test_a_device_floor_below_its_free_memory_lets_box2_run_and_the_default_still_holds_it() -> None:
    assert over_limit(BOX2, 4) is None
    assert over_limit(BOX2, MIN_AVAILABLE_GIB) == "memory-wait: available 5.8 GiB of 15.6 GiB < 8 GiB"


def test_the_reason_names_the_device_floor() -> None:
    reading = linux_reading(meminfo(int(3.5 * GIB_KB)), CALM)
    assert over_limit(reading, 4) == "memory-wait: available 3.5 GiB of 64.0 GiB < 4 GiB"
    assert over_limit(reading, 4.5) == "memory-wait: available 3.5 GiB of 64.0 GiB < 4.5 GiB"
