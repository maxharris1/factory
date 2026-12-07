from __future__ import annotations

from pathlib import Path

from lib.dashboard_flow import load_chart
from lib.dashboard_pages import ticket_detail, tickets
from tests.golden.pages import page_digests, page_name, record, snapshots, substitutions

NAME = page_name(__file__)

GOLDEN = {
    "tickets.CSS": "381084a5f2be20182876d9794216aaa9cbc407e662e2db03d5ce202d9cb8d821",
    "tickets.SCRIPT_TICKETS": "d3679aad742fb30c2c68f3e467c80f70582888fa681d3bf5cf4eda8462f6998a",
    "ticket_detail.CSS": "1a74c25f226b7075aab7b69b52d847210cd7c2477c7a1c13b2a57e9acf78200e",
    "ticket_detail.SCRIPT": "cccebc0c551661d730107a2784f234f7665dd71b802efa8a08af6349c4e3221b",
    "__BOARD__": "1fc47e145f2f205a69ad293bb59b350047e0a86610e124856b6b698beffd95a4",
    "__FLOWMAP__": "f1f5b59f415bb1819a43cc224e482179550367747cdb2569fcca9c2036264ba9",
    "seeded/__FLOWMAP__": "f1f5b59f415bb1819a43cc224e482179550367747cdb2569fcca9c2036264ba9",
    "hostile/__FLOWMAP__": "f1f5b59f415bb1819a43cc224e482179550367747cdb2569fcca9c2036264ba9",
    "empty/__FLOWMAP__": "f1f5b59f415bb1819a43cc224e482179550367747cdb2569fcca9c2036264ba9",
    "seeded/main": "7f2c6b4708768fb3208c39c0dd3cf8389f8e36c38e92fb6f3abfcbab8a158efc",
    "seeded/chrome": "7b44af7c757587575376ae673d6a9dc3730f016474de3b3b39406a943337ac03",
    "hostile/main": "7f2c6b4708768fb3208c39c0dd3cf8389f8e36c38e92fb6f3abfcbab8a158efc",
    "hostile/chrome": "bf9e629c7a21f3c53353ca4f5b999b890a42d8f54c4e886bc8492baa6db7bfc8",
    "empty/main": "e36d217e80efb19b357b57a0949ab9f065931c323ae9ab40c99774ec7aa34f38",
    "empty/chrome": "9325fb0ce6026ce6ea005e1224286e3f387fad7e8f7ea69cb3ae6606f37036f7",
}


def digests(root: Path) -> dict[str, str]:
    assets = {
        "tickets.CSS": tickets.CSS,
        "tickets.SCRIPT_TICKETS": tickets.SCRIPT_TICKETS,
        "ticket_detail.CSS": ticket_detail.CSS,
        "ticket_detail.SCRIPT": ticket_detail.SCRIPT,
        "__BOARD__": substitutions(None)["__BOARD__"],
        "__FLOWMAP__": substitutions(load_chart())["__FLOWMAP__"],
    }
    for case, snapshot in snapshots(root / "charts").items():
        assets[f"{case}/__FLOWMAP__"] = substitutions(snapshot.get("statechart"))["__FLOWMAP__"]
    return page_digests(NAME, assets, root / "pages")


def test_the_page_and_its_parts_are_byte_identical(tmp_path: Path) -> None:
    assert digests(tmp_path) == GOLDEN


if __name__ == "__main__":
    record(digests)
