from __future__ import annotations

from pathlib import Path

from lib.dashboard_pages import routing_editor, system
from tests.golden.pages import page_digests, page_name, record

NAME = page_name(__file__)

GOLDEN = {
    "system.CSS": "7a4b9ee5ed9888aef1daf7f95883970c117960b5501e56543e030adb0a82f3aa",
    "system.SCRIPT_LOG": "3ceb2a2103e9acb749ccd6b817bcdca1f0dc47842f6fd2c6b14c047c03a0548b",
    "system.SCRIPT_HEALTH": "9ec476eb14ec043347df05b264b09d0d591cd4ef47f5806825796b53d9f4ddca",
    "system.SCRIPT_COMPONENTS": "bc8d14f54bb5d024ae9c09abb84630b467bc1382f63be67f63badadea71fb9fb",
    "routing_editor.CSS": "e2021a0bdb86f12537d927ec0b2236b25ea7af43c1b7b667eda2ba2cab60f8cc",
    "routing_editor.SCRIPT": "023bf3362e45842b4e11d4f44d0129a606c3788e871a9b094b41872e5625783b",
    "seeded/main": "20d3536943d00bbdf672ab421f59d98a403c63783aa4734e9ac20fc37c8e1e96",
    "seeded/chrome": "cd54d221d833c80b96e78825599a5869cf473206bcb0fa8d34d1900e4bcdc1bb",
    "hostile/main": "20d3536943d00bbdf672ab421f59d98a403c63783aa4734e9ac20fc37c8e1e96",
    "hostile/chrome": "7c9b2b786d762cb6f42ab8b02b20fc49ad8d012ed9b3246586e5e5d3d8f49f64",
    "empty/main": "66967bc917bad565ec083c4199a31563e4eb311610beccaaf5ba5b80b10dde68",
    "empty/chrome": "d2b2cf0332c8836dbe27df870a253307b3d403bf918fd6ceee2e42f73f48bd6e",
}


def digests(root: Path) -> dict[str, str]:
    return page_digests(NAME, {
        "system.CSS": system.CSS,
        "system.SCRIPT_LOG": system.SCRIPT_LOG,
        "system.SCRIPT_HEALTH": system.SCRIPT_HEALTH,
        "system.SCRIPT_COMPONENTS": system.SCRIPT_COMPONENTS,
        "routing_editor.CSS": routing_editor.CSS,
        "routing_editor.SCRIPT": routing_editor.SCRIPT,
    }, root)


def test_the_page_and_its_parts_are_byte_identical(tmp_path: Path) -> None:
    assert digests(tmp_path) == GOLDEN


if __name__ == "__main__":
    record(digests)
