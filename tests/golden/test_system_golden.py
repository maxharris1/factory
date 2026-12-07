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
    "seeded/main": "a5719a8aad10c0233ab70eada6299fd298fef30d1966cd63a8ef635748930d43",
    "seeded/chrome": "77f522df0b5fa92f16d56490a6cb7425c8c014c50aaa78630b1cb6c299ecb550",
    "hostile/main": "a5719a8aad10c0233ab70eada6299fd298fef30d1966cd63a8ef635748930d43",
    "hostile/chrome": "6a43b4821e2eff1a55a69bb5a60ecb9343ef86a136ea2329f0d9c613612ee51d",
    "empty/main": "43514f42894829e7d311285e3bacaf55131b57bce88a43fac2255b5219afd957",
    "empty/chrome": "f561cb34eeb711043ec196e6fa8e93a7fb34f7592acef2af0218b3de0ba27c3f",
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
