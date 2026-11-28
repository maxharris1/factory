from __future__ import annotations

from pathlib import Path

from lib.dashboard_pages import routing_editor, system
from tests.golden.pages import page_digests, page_name, record

NAME = page_name(__file__)

GOLDEN = {
    "system.CSS": "5c600cf00c031880c09fb2c6e8d5ab9b74afefd30693613ec2634e2e5a76e701",
    "system.SCRIPT_LOG": "3ceb2a2103e9acb749ccd6b817bcdca1f0dc47842f6fd2c6b14c047c03a0548b",
    "system.SCRIPT_HEALTH": "3d0bbddf094e7caaba8887cb17183942d34282cf925c7dfc34df2a83af847f8d",
    "system.SCRIPT_COMPONENTS": "bc8d14f54bb5d024ae9c09abb84630b467bc1382f63be67f63badadea71fb9fb",
    "routing_editor.CSS": "8acb98863824fcdfedfae650b6f73666310932097cf83c5e72877d4cb753e416",
    "routing_editor.SCRIPT": "d2fcfa2f5a89a016ba41648970aa41b92dc2a04a2222508480ed5a944b349f6e",
    "seeded/main": "0006a2e6166dadeff12fa53c4b68f5d0b9748f6df4e18744ba0682a94e5f319b",
    "seeded/chrome": "77f522df0b5fa92f16d56490a6cb7425c8c014c50aaa78630b1cb6c299ecb550",
    "hostile/main": "0006a2e6166dadeff12fa53c4b68f5d0b9748f6df4e18744ba0682a94e5f319b",
    "hostile/chrome": "6a43b4821e2eff1a55a69bb5a60ecb9343ef86a136ea2329f0d9c613612ee51d",
    "empty/main": "1478447af00f3296524545170ca02f1c5fa7843d09e20d4324aa77f6580f979e",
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
