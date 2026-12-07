from __future__ import annotations

from pathlib import Path

from lib.dashboard_flow import load_chart
from lib.dashboard_pages import ticket_detail, tickets
from tests.golden.pages import page_digests, page_name, record, snapshots, substitutions

NAME = page_name(__file__)

GOLDEN = {
    "tickets.CSS": "381084a5f2be20182876d9794216aaa9cbc407e662e2db03d5ce202d9cb8d821",
    "tickets.SCRIPT_TICKETS": "27e7992c15d5c19711887717c5891d1a8d56c3953e10ca437c2ee5cccab8bca5",
    "ticket_detail.CSS": "7b678ef0662ad9c7a2228b24d09e7a5164f08c00346a80981393792dcb1950f6",
    "ticket_detail.SCRIPT": "51223f4277a7957f1c2f439c673959806855d3dcc7a9532124d03b9f3ada02eb",
    "__BOARD__": "1fc47e145f2f205a69ad293bb59b350047e0a86610e124856b6b698beffd95a4",
    "__FLOWMAP__": "6978f602ec10943b24e3a4bffe61979b03a5f59bee155c5f01d774d42ca1695b",
    "seeded/__FLOWMAP__": "6978f602ec10943b24e3a4bffe61979b03a5f59bee155c5f01d774d42ca1695b",
    "hostile/__FLOWMAP__": "6978f602ec10943b24e3a4bffe61979b03a5f59bee155c5f01d774d42ca1695b",
    "empty/__FLOWMAP__": "6978f602ec10943b24e3a4bffe61979b03a5f59bee155c5f01d774d42ca1695b",
    "seeded/main": "7f2c6b4708768fb3208c39c0dd3cf8389f8e36c38e92fb6f3abfcbab8a158efc",
    "seeded/chrome": "2201c7be45d40409eb0fbf5f13018e013a7eb124c274a61a5c166b0b9a9208e3",
    "hostile/main": "7f2c6b4708768fb3208c39c0dd3cf8389f8e36c38e92fb6f3abfcbab8a158efc",
    "hostile/chrome": "aefdc486c5334492cfccc309045514ed29e8bcbb9d86b39884172fa578803b3d",
    "empty/main": "e36d217e80efb19b357b57a0949ab9f065931c323ae9ab40c99774ec7aa34f38",
    "empty/chrome": "5a60863520a13b3eccbb300d41617cd866fe77dad9c7a2eac9a7d2c7ad208248",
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
