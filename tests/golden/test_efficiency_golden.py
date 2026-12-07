from __future__ import annotations

from pathlib import Path

import pytest

from lib.dashboard_pages import efficiency, routing
from lib.dashboard_telemetry import TELEMETRY_CSS
from tests.golden.pages import page_digests, page_name, record, substitutions

NAME = page_name(__file__)

GOLDEN = {
    "efficiency.CSS": "159fdfbcc55b166f35d0fc8a141641a773e92ee2a5fae1224a6ae0d777336120",
    "efficiency.SCRIPT": "4c4857a7d614330404637fd14728d4e132ca358960aca43be2082aeb2f160121",
    "routing.CSS": "dc65b1e85011b72b51cd43220f06e1aec2799f9830be999e5e016f9ccc7fe093",
    "routing.SCRIPT": "35c1737830a436631c343a2da11adb29c9fc681d1dbe6c4a3506a3283a562ba6",
    "TELEMETRY_CSS": "649dcbbee7a9591b4dac5c5d49a14247192fb5baffe024921698d935b8437071",
    "__TELEMETRY__": "7fb4c4391f67f4a9754662b0ff5e28ea5752458964920c0325495a2cb83f0a2c",
    "seeded/main": "59a2d241ad6053216102cff2cdef0ab661a86b9f2512c6646cb3d5d3c70430ef",
    "seeded/chrome": "3b197f7ca001b71eaf9e0acce3f35c4ce8f2b712de69d73052aceef7200320f1",
    "hostile/main": "ffd9414b919f6d38f9df39638c8c83f18893b6f58fcdb87ac1697f17d224655c",
    "hostile/chrome": "3c1fddde6803df46a9ed9847701a74dc1e6d039e7b9cec0d9bae4028543d101e",
    "empty/main": "353e678fbabae434a83fedf67a4792980990eb91105ef23049201e35a1629d52",
    "empty/chrome": "1a05b76b36af9f458dc00d239c3c558bb216ea55d8650129fd632fe72b405541",
}


def digests(root: Path) -> dict[str, str]:
    return page_digests(NAME, {
        "efficiency.CSS": efficiency.CSS,
        "efficiency.SCRIPT": efficiency.SCRIPT,
        "routing.CSS": routing.CSS,
        "routing.SCRIPT": routing.SCRIPT,
        "TELEMETRY_CSS": TELEMETRY_CSS,
        "__TELEMETRY__": substitutions(None)["__TELEMETRY__"],
    }, root)


@pytest.fixture(scope="module")
def rendered_digests(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    return digests(tmp_path_factory.mktemp("efficiency_golden"))


def test_the_golden_keys_are_exactly_the_page_and_its_parts(rendered_digests: dict[str, str]) -> None:
    assert rendered_digests.keys() == GOLDEN.keys()


@pytest.mark.parametrize("part", GOLDEN)
def test_the_page_and_its_parts_are_byte_identical(rendered_digests: dict[str, str], part: str) -> None:
    assert rendered_digests[part] == GOLDEN[part]


if __name__ == "__main__":
    record(digests)
