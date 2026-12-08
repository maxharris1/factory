from __future__ import annotations

from pathlib import Path

from lib.dashboard_pages import ci, cockpit, counts, lanes
from tests.golden.pages import page_digests, page_name, record, substitutions

NAME = page_name(__file__)

GOLDEN = {
    "lanes.CSS": "ddce85967c7596e22bef34c475661b2de8a4572009a16f2c6649e59e9be75d26",
    "lanes.SCRIPT": "e69c31bd0efb47890056a9e17950e67e8540caaa1959d94c917a8162110f3d2c",
    "ci.CSS": "544cfa203943aaabe9f99f5e42e54dfed2fb9d9d4a505db18a8b125e2b12c883",
    "ci.SCRIPT": "b911e0070f5debca7d894695d5484929f5abc168b05e1665bc793351c463bc34",
    "cockpit.CSS": "b4a22253c8f8d79d52557f43efaf97b8d99fe8ec71eb5eb295234e5ee1d84f4c",
    "cockpit.SCRIPT": "1bdbdfc67c97c017710074281203cd90321d4132c7b9204cb62f9fab823cbe50",
    "counts.CSS": "fc5e8cfaa290c726bc5d6a5fb5bff25dd9bbff75864feb867f4419cbabc0ca02",
    "counts.SCRIPT": "c65d30a7f29d994eb2324ccc339defe2ad8edc7da28db9f6d21b854f4af30c0a",
    "__LANES__": "4cc537dfc4ec60513c7e6e521bd45b2fb094fde8b0aa999159fc78174c326d10",
    "seeded/main": "772139303fa08489da4933b14a7053046a6f30ad6aff0a016cb66dd514b31f7b",
    "seeded/chrome": "d4524b9cd57133ccd42044ef1b217d784aba49c997d093d761ee3d590ebc3a7a",
    "hostile/main": "772139303fa08489da4933b14a7053046a6f30ad6aff0a016cb66dd514b31f7b",
    "hostile/chrome": "b4acd9410a9c5cbc4444fd624521709376eb50c0b8f929e4b9b328464bc5e647",
    "empty/main": "0a5da8f27f8d251de6e625ad1456e7aef3bb7f4f9b329da22b6a56c17d158dc8",
    "empty/chrome": "f69e2f3367c869ccdaefc1e34b2a39126591fa5d1dd5163c5bf5dfb0d4563775",
}


def digests(root: Path) -> dict[str, str]:
    return page_digests(NAME, {
        "lanes.CSS": lanes.CSS,
        "lanes.SCRIPT": lanes.SCRIPT,
        "ci.CSS": ci.CSS,
        "ci.SCRIPT": ci.SCRIPT,
        "cockpit.CSS": cockpit.CSS,
        "cockpit.SCRIPT": cockpit.SCRIPT,
        "counts.CSS": counts.CSS,
        "counts.SCRIPT": counts.SCRIPT,
        "__LANES__": substitutions(None)["__LANES__"],
    }, root)


def test_the_page_and_its_parts_are_byte_identical(tmp_path: Path) -> None:
    assert digests(tmp_path) == GOLDEN


if __name__ == "__main__":
    record(digests)
