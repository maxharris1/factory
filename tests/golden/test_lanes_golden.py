from __future__ import annotations

from pathlib import Path

from lib.dashboard_pages import ci, cockpit, counts, lanes
from tests.golden.pages import page_digests, page_name, record, substitutions

NAME = page_name(__file__)

GOLDEN = {
    "lanes.CSS": "74ccdf78b713bfd134ffc67c2db598aa04efa9431d9b85a5e77a855c4c13ba1f",
    "lanes.SCRIPT": "8084ef114a70238c6a6340c57c3f7ca5b3ac0c9965c3a2ab8f96e02967ae3f43",
    "ci.CSS": "544cfa203943aaabe9f99f5e42e54dfed2fb9d9d4a505db18a8b125e2b12c883",
    "ci.SCRIPT": "b911e0070f5debca7d894695d5484929f5abc168b05e1665bc793351c463bc34",
    "cockpit.CSS": "b4a22253c8f8d79d52557f43efaf97b8d99fe8ec71eb5eb295234e5ee1d84f4c",
    "cockpit.SCRIPT": "1bdbdfc67c97c017710074281203cd90321d4132c7b9204cb62f9fab823cbe50",
    "counts.CSS": "fc5e8cfaa290c726bc5d6a5fb5bff25dd9bbff75864feb867f4419cbabc0ca02",
    "counts.SCRIPT": "c65d30a7f29d994eb2324ccc339defe2ad8edc7da28db9f6d21b854f4af30c0a",
    "__LANES__": "48d91d4932970593921a052e0a3e1e28fa3a854af45f4cde89adabeb497e3a95",
    "seeded/main": "772139303fa08489da4933b14a7053046a6f30ad6aff0a016cb66dd514b31f7b",
    "seeded/chrome": "93ad3ca0eb36a1d294ab167bcb6b1242ae900fe0db81c0cefcdd119288ef6308",
    "hostile/main": "772139303fa08489da4933b14a7053046a6f30ad6aff0a016cb66dd514b31f7b",
    "hostile/chrome": "794be4754f2624a81b9d295c9aaedfe234da12e1633e2a44a8fed77560b1a3fa",
    "empty/main": "0a5da8f27f8d251de6e625ad1456e7aef3bb7f4f9b329da22b6a56c17d158dc8",
    "empty/chrome": "2daa26c130e43cf3716873a27dc86223f95e191cb27a350787dc68a93607f00e",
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
