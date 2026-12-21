import copy
import ipaddress
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from lib import qa_capabilities
from lib.factory_md import (
    QA_PROFILES,
    QaConfig,
    QaLane,
    QaLanePrerequisites,
    QaLaneProfile,
    QaRunner,
    load_factory_md,
    parse_factory_md,
    qa_lane_origin,
    trust_front_matter_changed,
    validate_qa_lane_profiles,
)
from lib.journeys import FeatureJourney, FeatureMap, Journey, QaCheck, QaPlan
from lib.qa_lane_profiles import REASON_CODES, LaneSelection, format_diagnostic, policy_identity, select_qa_lane

ROOT = Path(__file__).resolve().parents[1]

VALID = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "merge",
    "skills": [],
}

MIN_QA = {
    "enabled": True,
    "runners": ["claude-cloud"],
    "profile": "none",
    "claude_cloud": {"environment": "qa-env"},
    "lane": {"boot": "bash boot.sh", "base_url": "http://127.0.0.1:8080"},
}


def with_qa(qa: object) -> dict:
    data = copy.deepcopy(VALID)
    data["qa"] = qa
    return data


def qa_text(qa: object) -> str:
    return "---\n" + yaml.safe_dump(with_qa(qa), sort_keys=False) + "---\n"


def _lane(**overrides: object) -> dict:
    return {"boot": "bash boot-light.sh", "base_url": "http://127.0.0.1:8080", **overrides}


def _profile(journeys: object = ("j-a",), lane: object | None = None, **extra: object) -> dict:
    return {
        "journeys": list(journeys) if isinstance(journeys, tuple) else journeys,
        "lane": _lane() if lane is None else lane,
        **extra,
    }


def _qa_with_profiles(profiles: object, **qa_overrides: object) -> dict:
    return {**MIN_QA, **qa_overrides, "lane_profiles": profiles}


def test_parser_matrix_accepts_complete_profiles(tmp_path: Path) -> None:
    qa = _qa_with_profiles(
        {
            "zeta": {
                "journeys": ["j-b", "j-a"],
                "lane": {
                    "boot": "bash boot-z.sh",
                    "base_url": "http://127.0.0.1:8080/z",
                    "doctor": ["curl -fsS http://127.0.0.1:8080/health"],
                    "recover": "bash recover-z.sh",
                    "prerequisites": {"executables": ["deno"], "boot_files": ["scripts/boot-z.sh"]},
                },
            },
            "alpha": {
                "journeys": ["j-c"],
                "lane": {"boot": "bash boot-a.sh", "base_url": "http://127.0.0.1:8080"},
            },
        }
    )
    expected = (
        QaLaneProfile(
            id="alpha",
            journeys=("j-c",),
            lane=QaLane(boot="bash boot-a.sh", base_url="http://127.0.0.1:8080"),
        ),
        QaLaneProfile(
            id="zeta",
            journeys=("j-a", "j-b"),
            lane=QaLane(
                boot="bash boot-z.sh",
                base_url="http://127.0.0.1:8080/z",
                doctor=("curl -fsS http://127.0.0.1:8080/health",),
                recover="bash recover-z.sh",
                prerequisites=QaLanePrerequisites(("deno",), ("scripts/boot-z.sh",)),
            ),
        ),
    )
    text = qa_text(qa)
    config, findings = parse_factory_md(text)
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.lane_profiles == expected

    path = tmp_path / "factory.md"
    path.write_text(text, encoding="utf-8")
    loaded, load_findings = load_factory_md(path)
    assert load_findings == []
    assert loaded == config

    port_eq = _qa_with_profiles(
        {"fast": _profile(("j-1",), _lane(base_url="http://127.0.0.1/app"))},
        lane={"boot": "bash boot.sh", "base_url": "http://127.0.0.1:80"},
    )
    cfg_eq, eq_findings = parse_factory_md(qa_text(port_eq))
    assert eq_findings == [] and cfg_eq is not None and cfg_eq.qa is not None

    for default_url, profile_url in (
        ("http://xn---demo-vbe9aya.example/", "http://XN---DEMO-VBE9AYA.EXAMPLE/sub"),
        ("http://[::1]:8080/", "http://[0:0:0:0:0:0:0:1]:8080/app"),
        ("http://[::ffff:127.0.0.1]/", "http://[::ffff:7f00:1]:80/app"),
        ("http://example.com/", "http://Example.COM:80/κος"),
        ("http://app_server:3000", "http://APP_SERVER:3000/app"),
        ("http://example.com./", "http://EXAMPLE.COM.:80/app"),
    ):
        same_origin = _qa_with_profiles(
            {"fast": _profile(("j-1",), _lane(base_url=profile_url))},
            lane={"boot": "bash boot.sh", "base_url": default_url},
        )
        cfg_same, same_findings = parse_factory_md(qa_text(same_origin))
        assert same_findings == [] and cfg_same is not None and cfg_same.qa is not None
        assert len(cfg_same.qa.lane_profiles) == 1

    disabled = {"enabled": False, "lane": MIN_QA["lane"], "lane_profiles": {"fast": _profile()}}
    cfg_off, off_findings = parse_factory_md(qa_text(disabled))
    assert off_findings == [] and cfg_off is not None and cfg_off.qa is None


_REFUSE_CASES = [
    pytest.param(_qa_with_profiles({}), id="empty-mapping"),
    pytest.param(_qa_with_profiles([_profile()]), id="list-form"),
    pytest.param(_qa_with_profiles({"fast": "bad"}), id="entry-not-mapping"),
    pytest.param(_qa_with_profiles({"fast": {"lane": _lane()}}), id="missing-journeys"),
    pytest.param(_qa_with_profiles({"fast": {"journeys": ["j-a"]}}), id="missing-lane"),
    pytest.param(_qa_with_profiles({"fast": _profile(lane="bash boot.sh")}), id="lane-not-mapping"),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane={"base_url": "http://127.0.0.1:8080"})}),
        id="missing-lane-boot",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane={"boot": "bash boot.sh"})}),
        id="missing-lane-base-url",
    ),
    pytest.param(_qa_with_profiles({"fast": _profile(journeys=[])}), id="empty-journeys"),
    pytest.param(_qa_with_profiles({"fast": _profile(journeys="j-a")}), id="journeys-not-list"),
    pytest.param(_qa_with_profiles({"fast": _profile(journeys=["new:x"])}), id="journey-new-prefix"),
    pytest.param(_qa_with_profiles({"fast": _profile(journeys=["*"])}), id="journey-wildcard"),
    pytest.param(_qa_with_profiles({"fast": _profile(journeys=["UPPER"])}), id="journey-upper"),
    pytest.param(_qa_with_profiles({"fast": _profile(journeys=[123])}), id="journey-non-str"),
    pytest.param(_qa_with_profiles({"fast": _profile(journeys=["j-a", "j-a"])}), id="duplicate-journey"),
    pytest.param(
        _qa_with_profiles({"fast": _profile(journeys=[f"j-{i}" for i in range(33)])}),
        id="too-many-journeys",
    ),
    pytest.param(_qa_with_profiles({"BAD_ID": _profile()}), id="bad-profile-id"),
    pytest.param(_qa_with_profiles({"default": _profile()}), id="reserved-default"),
    pytest.param(_qa_with_profiles({"full": _profile()}), id="reserved-full"),
    pytest.param(_qa_with_profiles({"none": _profile()}), id="reserved-none"),
    pytest.param(_qa_with_profiles({"full-stack": _profile()}), id="reserved-full-stack"),
    pytest.param(_qa_with_profiles({"supabase": _profile()}), id="reserved-supabase"),
    pytest.param(
        _qa_with_profiles({f"p-{i}": _profile(journeys=[f"j-{i}"]) for i in range(9)}),
        id="too-many-profiles",
    ),
    pytest.param(
        _qa_with_profiles({"p1": _profile(journeys=["j-a", "j-x"]), "p2": _profile(journeys=["j-x"])}),
        id="overlap",
    ),
    *[
        pytest.param(_qa_with_profiles({"fast": _profile(**{key: 1})}), id=f"profile-key-{key}")
        for key in (
            "priority", "order", "fallback", "extends",
            "runners", "claude_cloud", "model", "environment",
            "gate", "visual_hold", "timeout_minutes",
            "evidence", "video", "trace", "secrets", "outside", "setup", "fixtures", "verify", "profile",
        )
    ],
    *[
        pytest.param(_qa_with_profiles({"fast": _profile(lane=_lane(**{key: "x"}))}), id=f"lane-key-{key}")
        for key in ("runners", "claude_cloud", "model", "gate", "timeout_minutes", "evidence", "secrets", "verify", "profile")
    ],
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(base_url="http://localhost:8080"))}),
        id="origin-other-host",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(base_url="https://127.0.0.1:8080"))}),
        id="origin-other-scheme",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(base_url="http://127.0.0.1:8081"))}),
        id="origin-other-port",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(base_url="http://user@127.0.0.1:8080"))}),
        id="origin-userinfo",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(base_url="ftp://127.0.0.1:8080"))}),
        id="origin-ftp",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(base_url="http://127.0.0.1:0"))}),
        id="origin-port-zero",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://ΚΟΣ-demo.example"))},
            lane={"boot": "bash boot.sh", "base_url": "http://κος-demo.example/"},
        ),
        id="origin-idn-final-sigma",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://κος-demo.example/sub"))},
            lane={"boot": "bash boot.sh", "base_url": "http://κος-demo.example/"},
        ),
        id="origin-idn-unverifiable",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://ẞ.example"))},
            lane={"boot": "bash boot.sh", "base_url": "http://ß.example/"},
        ),
        id="origin-idn-sharp-s",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://xn---demo-vbe9a6a.example"))},
            lane={"boot": "bash boot.sh", "base_url": "http://xn---demo-vbe9aya.example/"},
        ),
        id="origin-punycode-mismatch",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://ex%61mple.com"))},
            lane={"boot": "bash boot.sh", "base_url": "http://example.com/"},
        ),
        id="origin-percent-encoded-host",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://example.com."))},
            lane={"boot": "bash boot.sh", "base_url": "http://example.com/"},
        ),
        id="origin-trailing-dot-mismatch",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://127.1:8080"))},
        ),
        id="origin-noncanonical-ipv4-short",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://127.0.0.1.:8080"))},
        ),
        id="origin-noncanonical-ipv4-dot",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://[::1%25eth0]:8080"))},
            lane={"boot": "bash boot.sh", "base_url": "http://[::1]:8080"},
        ),
        id="origin-ipv6-zone",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://[::1%25eth0]:8080"))},
            lane={"boot": "bash boot.sh", "base_url": "http://[::1%25eth0]:8080"},
        ),
        id="origin-ipv6-zone-both",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://256.0.0.1:8080"))},
            lane={"boot": "bash boot.sh", "base_url": "http://256.0.0.1:8080"},
        ),
        id="origin-invalid-ipv4-both",
    ),
    pytest.param(
        _qa_with_profiles(
            {"fast": _profile(lane=_lane(base_url="http://%ce%9a%ce%9f%ce%a3-demo.example"))},
            lane={"boot": "bash boot.sh", "base_url": "http://%ce%ba%ce%bf%cf%82-demo.example/"},
        ),
        id="origin-percent-encoded-idn",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(prerequisites={"executables": ["../bad"]}))}),
        id="bad-prerequisites",
    ),
    pytest.param(
        _qa_with_profiles({"fast": _profile(lane=_lane(prerequisites={"extra_key": ["x"]}))}),
        id="unknown-prerequisite-key",
    ),
    pytest.param(
        {**{k: v for k, v in MIN_QA.items() if k != "lane"}, "lane_profiles": {"fast": _profile()}},
        id="no-default-lane",
    ),
    pytest.param(
        {"enabled": False, "lane_profiles": {"fast": _profile()}},
        id="disabled-no-default-lane",
    ),
]


@pytest.mark.parametrize("qa", _REFUSE_CASES)
def test_parser_matrix_refuses(qa: dict) -> None:
    config, findings = parse_factory_md(qa_text(qa))
    assert config is None
    errors = [f.message for f in findings if f.severity == "error"]
    assert any("qa.lane_profiles" in msg for msg in errors)


@pytest.mark.parametrize("qa", _REFUSE_CASES)
def test_parser_matrix_lenient_keeps_full_lane(qa: dict) -> None:
    config, findings = parse_factory_md(qa_text(qa), strict=False)
    assert config is not None
    assert findings and all(f.severity == "warning" for f in findings)
    assert any(f.message.startswith("qa.lane_profiles is off: ") for f in findings)
    if qa.get("enabled") and "lane" in qa:
        plain, plain_findings = parse_factory_md(
            qa_text({k: v for k, v in qa.items() if k != "lane_profiles"}), strict=False
        )
        assert plain_findings == [] and plain is not None and plain.qa is not None
        assert config.qa is not None
        assert config.qa.lane == plain.qa.lane
        assert config.qa.lane_profiles == ()
        assert config.qa == plain.qa
        assert findings[-1].message.startswith("qa.lane_profiles is off: ")
    else:
        assert config.qa is None


def test_parser_matrix_findings_do_not_echo(tmp_path: Path) -> None:
    canaries = [
        "CANARY_PROFILE_ID",
        "canary_profile_key",
        "canary_lane_key",
        "canary_prereq_key",
        "canary-boot-cmd",
        "canary-host.example",
        "canary-secret-user",
        "canary-journey",
        "canary-file",
    ]
    qa = _qa_with_profiles(
        {
            "CANARY_PROFILE_ID": {
                "journeys": ["new:canary-journey"],
                "canary_profile_key": "secret",
                "lane": {
                    "boot": "bash canary-boot-cmd",
                    "base_url": "http://canary-secret-user@canary-host.example:9999/p",
                    "canary_lane_key": "secret",
                    "prerequisites": {
                        "boot_files": ["../canary-file"],
                        "canary_prereq_key": ["x"],
                    },
                },
            }
        }
    )
    _assert_private_findings(tmp_path, qa, canaries)


def _assert_private_findings(tmp_path: Path, qa: dict, canaries: list[str]) -> None:
    text = qa_text(qa)
    for strict in (True, False):
        _cfg, findings = parse_factory_md(text, strict=strict)
        joined = "\n".join(f.message for f in findings)
        assert "qa.lane_profiles[0]" in joined
        for canary in canaries:
            assert canary not in joined

    path = tmp_path / "factory.md"
    path.write_text(text, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "bin/orch"), "check-config", "--factory", str(path), "--allow-placeholders"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "qa.lane_profiles[0]" in output
    for canary in canaries:
        assert canary not in output


def test_parser_matrix_validate_direct() -> None:
    assert qa_lane_origin("http://h") == ("http", "h", 80)
    assert qa_lane_origin("http://h") == qa_lane_origin("http://h:80")
    assert qa_lane_origin("HTTP://Example.COM/a") == ("http", "example.com", 80)
    assert qa_lane_origin("https://Example.COM") == qa_lane_origin("HTTPS://example.com:443/b")
    assert qa_lane_origin("http://[::1]") == ("http", "::1", 80)
    assert qa_lane_origin("http://[0:0:0:0:0:0:0:1]") == ("http", "::1", 80)
    assert qa_lane_origin("http://[::ffff:127.0.0.1]") == ("http", "::ffff:7f00:1", 80)
    assert qa_lane_origin("http://[::ffff:7f00:1]") == ("http", "::ffff:7f00:1", 80)
    assert qa_lane_origin("http://[::ffff:0.0.0.0]") == ("http", "::ffff:0:0", 80)
    assert qa_lane_origin("http://[0:0:0:0:0:0:0:0]") == ("http", "::", 80)
    assert qa_lane_origin("http://[fe80:0:0:0:0:0:0:0]") == ("http", "fe80::", 80)
    assert qa_lane_origin("http://[1:0:0:2:0:0:0:3]") == ("http", "1:0:0:2::3", 80)
    assert qa_lane_origin("http://[1:0:0:2:0:0:3:4]") == ("http", "1::2:0:0:3:4", 80)
    assert qa_lane_origin("http://[1:0:2:3:4:5:6:7]") == ("http", "1:0:2:3:4:5:6:7", 80)
    assert qa_lane_origin("http://xn---demo-vbe9aya.example/") == ("http", "xn---demo-vbe9aya.example", 80)
    assert qa_lane_origin("http://XN---DEMO-VBE9AYA.EXAMPLE") == ("http", "xn---demo-vbe9aya.example", 80)
    assert qa_lane_origin("http://example.com.") == ("http", "example.com.", 80)
    assert qa_lane_origin("http://example.com.") != qa_lane_origin("http://example.com")
    for bad_url in [
        None, 123, "", " http://h", "http://h ", "http://h/a b", "http://h/\x00", "http://h/\x7f",
        "ftp://h", "ws://h", "http://u@h", "http://u:p@h", "http://a\\@b",
        "http://", "http:///p", "http://:80", "http://h:0", "http://h:99999", "http://h:-1", "http://h:abc",
        "http://κος-demo.example/", "http://ΚΟΣ-demo.example", "http://ß.example", "http://ẞ.example",
        "http://ex%61mple.com", "http://%ce%ba%ce%bf%cf%82-demo.example",
        "http://127.1", "http://0x7f.0.0.1", "http://0177.0.0.1", "http://2130706433",
        "http://127.0.0.1.", "http://127.0.0.01", "http://256.0.0.1", "http://foo.123",
        "http://[::1%25eth0]", "http://[::1%eth0]", "http://[not-an-ip]",
        "http://.", "http://..", "http://.example.com", "http://example..com", "http://example.com..",
        "http://example.com:80:80", "http://example.com:8_0", "http://example.com:+80",
    ]:
        assert qa_lane_origin(bad_url) is None

    default_lane = QaLane(boot="bash boot.sh", base_url="http://Example.COM:80")
    valid = (QaLaneProfile("fast", ("j-1",), QaLane(boot="bash b.sh", base_url="HTTP://example.com/sub")),)
    assert validate_qa_lane_profiles((), None) == []
    assert validate_qa_lane_profiles(valid, default_lane) == []

    bad_cases: list[tuple[object, QaLane | None]] = [
        ([], default_lane),
        (("not-a-profile",), default_lane),
        (valid, None),
        (valid, QaLane(boot=" ", base_url="http://example.com")),
        (valid, QaLane(boot="b", base_url="http://example.com", prerequisites=QaLanePrerequisites(("../x",)))),
        (tuple(QaLaneProfile(f"p-{i}", (f"j-{i}",), default_lane) for i in range(9)), default_lane),
        ((QaLaneProfile("BAD", ("j-1",), default_lane),), default_lane),
        ((QaLaneProfile("default", ("j-1",), default_lane),), default_lane),
        ((QaLaneProfile("p1", ("j-1",), default_lane), QaLaneProfile("p1", ("j-2",), default_lane)), default_lane),
        ((QaLaneProfile("p1", (), default_lane),), default_lane),
        ((QaLaneProfile("p1", tuple(f"j-{i}" for i in range(33)), default_lane),), default_lane),
        ((QaLaneProfile("p1", ("new:x",), default_lane),), default_lane),
        ((QaLaneProfile("p1", ("j-1", "j-1"), default_lane),), default_lane),
        ((QaLaneProfile("p1", ("j-1",), default_lane), QaLaneProfile("p2", ("j-1",), default_lane)), default_lane),
        ((QaLaneProfile("p1", ("j-1",), "not-lane"),), default_lane),
        ((QaLaneProfile("p1", ("j-1",), QaLane(boot=" ", base_url="http://example.com")),), default_lane),
        ((QaLaneProfile("p1", ("j-1",), QaLane(boot="b", base_url="http://example.com", recover=" ")),), default_lane),
        ((QaLaneProfile("p1", ("j-1",), QaLane(boot="b", base_url="http://example.com", doctor=(" ",))),), default_lane),
        (
            (QaLaneProfile("p1", ("j-1",), QaLane(boot="b", base_url="http://example.com", prerequisites=QaLanePrerequisites(("../x",)))),),
            default_lane,
        ),
        ((QaLaneProfile("p1", ("j-1",), QaLane(boot="b", base_url="http://u@example.com")),), default_lane),
        ((QaLaneProfile("p1", ("j-1",), QaLane(boot="b", base_url="http://other.example")),), default_lane),
    ]
    for profiles, base in bad_cases:
        errs = validate_qa_lane_profiles(profiles, base, field="custom")
        assert errs and errs[0].startswith("custom")


def test_qa_lane_origin_ipv6_independent_of_stdlib_str(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_str = ipaddress.IPv6Address.__str__

    def rfc5952_v4_mapped_str(self: ipaddress.IPv6Address) -> str:
        if self.ipv4_mapped is not None:
            return f"::ffff:{self.ipv4_mapped}"
        return orig_str(self)

    monkeypatch.setattr(ipaddress.IPv6Address, "__str__", rfc5952_v4_mapped_str)
    assert qa_lane_origin("http://[::ffff:127.0.0.1]") == ("http", "::ffff:7f00:1", 80)
    assert qa_lane_origin("http://[::ffff:7f00:1]") == ("http", "::ffff:7f00:1", 80)
    assert qa_lane_origin("http://[::ffff:0.0.0.0]") == ("http", "::ffff:0:0", 80)
    assert qa_lane_origin("http://[::ffff:127.0.0.1]") == qa_lane_origin("http://[0:0:0:0:0:ffff:7f00:1]:80")


def test_parser_matrix_trust_change() -> None:
    base = qa_text(MIN_QA)
    with_p1 = qa_text(_qa_with_profiles({"fast": _profile(("j-a",))}))
    edited = qa_text(_qa_with_profiles({"fast": _profile(("j-a", "j-b"))}))
    assert trust_front_matter_changed(base, with_p1) is True
    assert trust_front_matter_changed(with_p1, base) is True
    assert trust_front_matter_changed(with_p1, edited) is True
    assert trust_front_matter_changed(with_p1, with_p1) is False
    assert trust_front_matter_changed(with_p1, with_p1 + "Body prose\n") is False


def test_parser_matrix_legacy_unchanged() -> None:
    config, findings = parse_factory_md(qa_text(MIN_QA))
    assert findings == [] and config is not None
    assert config.qa == QaConfig(
        runners=(QaRunner("claude-cloud", "qa-env"),),
        lane=QaLane(boot="bash boot.sh", base_url="http://127.0.0.1:8080"),
        profile="none",
        lane_profiles=(),
    )

    for label in QA_PROFILES:
        plain_cfg, f1 = parse_factory_md(qa_text({**MIN_QA, "profile": label}))
        prof_cfg, f2 = parse_factory_md(qa_text(_qa_with_profiles({"fast": _profile()}, profile=label)))
        assert f1 == [] and f2 == []
        assert plain_cfg is not None and plain_cfg.qa is not None
        assert prof_cfg is not None and prof_cfg.qa is not None
        assert plain_cfg.qa.profile == label
        assert prof_cfg.qa.profile == label
        for browser in (False, True):
            assert qa_capabilities.describe(prof_cfg.qa, browser=browser) == qa_capabilities.describe(
                plain_cfg.qa, browser=browser
            )

    legacy_unknown = {**MIN_QA, "lane": {**MIN_QA["lane"], "extra": "unused"}}
    cfg_lenient, warnings = parse_factory_md(qa_text(legacy_unknown), strict=False)
    assert cfg_lenient is not None and cfg_lenient.qa is not None
    assert [(w.severity, w.message) for w in warnings] == [("warning", "unknown field 'qa.lane.extra'")]


_FAST = QaLaneProfile("fast", ("j-a", "j-b"), QaLane(**_lane(doctor=("check",), recover="recover.sh")))
_OTHER = QaLaneProfile("other", ("j-c",), QaLane(**_lane(boot="other.sh")))
_QA = QaConfig(
    runners=(QaRunner("claude-cloud", "qa-env"),),
    lane=QaLane(**MIN_QA["lane"]),
    profile="none",
    verify="verify-app",
    lane_profiles=(_FAST, _OTHER),
)
_MAP = FeatureMap(
    "verify-app", "skills/verify-app",
    tuple(FeatureJourney(j, f"features/{j}.md") for j in ("j-a", "j-b", "j-c", "full")),
)
_PLAN = QaPlan(
    "verify-app", "a" * 40,
    tuple(Journey(j.id) for j in _MAP.journeys) + (Journey("fresh", new=True), Journey("unknown")),
    (
        QaCheck("ac-1", ("j-a",), "qa(j-c): needs full-stack"),
        QaCheck("ac-2", ("j-b",), ""),
        QaCheck("ac-3", ("j-c",), ""),
        QaCheck("ac-4", ("full",), "qa(j-a): fast"),
        QaCheck("ac-5", ("fresh",), ""),
        QaCheck("ac-6", ("unknown",), ""),
        QaCheck("ac-7", (), "qa(j-a): fast"),
        QaCheck("ac-8", ("j-a", "absent"), ""),
        QaCheck("ac-9", ("j-a", "j-b"), ""),
        QaCheck("ac-10", ("j-a", "j-c"), ""),
        QaCheck("ac-11", ("j-a", "full"), ""),
    ),
)


@pytest.mark.parametrize("selected", [["ac-1"], ["ac-9"], ["ac-1", "ac-2"], ["ac-2", "ac-1", "ac-2"]])
def test_table_tests_targeted_and_multi_check(selected):
    before = copy.deepcopy((_QA, _PLAN, _MAP, selected))
    result = select_qa_lane(_QA, plan=_PLAN, feature_map=_MAP, selected_checks=selected)
    assert result == LaneSelection(_FAST.lane, "fast", False, "variant_selected", policy_identity(_QA))
    assert result.lane is _FAST.lane
    assert (_QA, _PLAN, _MAP, selected) == before


_FALLBACK_CASES = [
    ("no_variants", dict(qa=replace(_QA, lane_profiles=()))),
    ("invalid_policy", dict(qa=replace(_QA, lane_profiles=[]))),
    ("invalid_policy", dict(qa=replace(_QA, lane_profiles=(_FAST, replace(_OTHER, journeys=("j-b",)))))),
    ("invalid_policy", dict(qa=replace(_QA, lane_profiles=(replace(_FAST, id="default"),)))),
    ("invalid_policy", dict(qa=replace(_QA, lane=replace(_QA.lane, base_url="http://elsewhere")))),
    ("exploratory_run", dict(exploratory=True)),
    ("exploratory_run", dict(exploratory=0)),
    ("untrusted_binding", dict(trusted=False)),
    ("untrusted_binding", dict(trusted="true")),
    ("missing_binding", dict(plan=None)),
    ("missing_binding", dict(feature_map=None)),
    ("missing_binding", dict(qa=replace(_QA, verify=None))),
    ("missing_binding", dict(plan=replace(_PLAN, verify="other"))),
    ("missing_binding", dict(feature_map=replace(_MAP, verify="other"))),
    ("missing_binding", dict(plan=replace(_PLAN, base_sha="bad"))),
    ("missing_binding", dict(plan=replace(_PLAN, journeys=_PLAN.journeys * 2))),
    ("missing_binding", dict(plan=replace(_PLAN, checks=_PLAN.checks * 2))),
    ("missing_binding", dict(feature_map=replace(_MAP, journeys=_MAP.journeys * 2))),
    ("missing_binding", dict(plan=replace(_PLAN, journeys=(Journey("j-a"), Journey("INVALID"))))),
    ("missing_binding", dict(feature_map=replace(_MAP, journeys=(Journey("j-a"),)))),
    ("missing_binding", dict(plan=replace(_PLAN, journeys=(Journey("j-a", new=0),)))),
    ("missing_binding", dict(plan=replace(_PLAN, checks=(QaCheck("ac-0", ("j-a",), ""),)))),
    ("missing_binding", dict(plan=replace(_PLAN, checks=(QaCheck("ac-1", ["j-a"], ""),)))),
    ("missing_binding", dict(feature_map=replace(_MAP, journeys=()))),
    *(("missing_binding", dict(selected_checks=value)) for value in (None, "ac-1", b"", bytearray(), {"ac-1"})),
    ("empty_selection", dict(selected_checks=[])),
    ("unbound_check", dict(plan=replace(_PLAN, checks=(QaCheck("ac-1", ("j-a", "BAD"), ""),)))),
    *(("unbound_check", dict(selected_checks=["ac-1", ac])) for ac in ("ac-7", "ac-8", "ac-99", "bad", [])),
    ("new_journey", dict(selected_checks=["ac-5"])),
    ("new_journey", dict(plan=replace(_PLAN, journeys=(Journey("j-a", new=True),)))),
    ("unknown_journey", dict(selected_checks=["ac-6"])),
    ("unknown_journey", dict(feature_map=replace(_MAP, journeys=_MAP.journeys[1:]))),
    ("journey_not_covered", dict(selected_checks=["ac-4"])),
    ("mixed_requirements", dict(selected_checks=["ac-10"])),
    ("mixed_requirements", dict(selected_checks=["ac-11"])),
    ("mixed_requirements", dict(selected_checks=["ac-1", "ac-3"])),
    ("mixed_requirements", dict(selected_checks=["ac-1", "ac-4"])),
]


@pytest.mark.parametrize("reason,overrides", _FALLBACK_CASES)
def test_table_tests_retain_full_lane(reason, overrides):
    inputs = dict(qa=_QA, plan=_PLAN, feature_map=_MAP, selected_checks=("ac-1",)) | overrides
    result = select_qa_lane(**inputs)
    assert result == LaneSelection(inputs["qa"].lane, None, True, reason, policy_identity(inputs["qa"]))
    assert result.lane is inputs["qa"].lane


def test_table_tests_reason_coverage():
    assert set(REASON_CODES) == {"variant_selected", *(reason for reason, _ in _FALLBACK_CASES)}


@pytest.mark.parametrize("verify", ["", "verify app"])
def test_table_tests_invalid_shared_verify(verify):
    qa = replace(_QA, verify=verify)
    result = select_qa_lane(
        qa, plan=replace(_PLAN, verify=verify),
        feature_map=replace(_MAP, verify=verify), selected_checks=["ac-1"],
    )
    assert result == LaneSelection(_QA.lane, None, True, "missing_binding", policy_identity(qa))


@pytest.mark.parametrize(
    "checks,reason",
    [
        (["ac-1", "ac-4", "ac-6"], "unknown_journey"),
        (["ac-1", "ac-6", "ac-5"], "new_journey"),
        (["ac-1", "ac-5", "ac-7"], "unbound_check"),
    ],
)
def test_table_tests_failure_precedence(checks, reason):
    for selected in (checks, checks[::-1]):
        result = select_qa_lane(_QA, plan=_PLAN, feature_map=_MAP, selected_checks=selected)
        assert result == LaneSelection(_QA.lane, None, True, reason, policy_identity(_QA))


@pytest.mark.parametrize("label", QA_PROFILES)
@pytest.mark.parametrize("runner", ["cursor-cloud", "claude-cloud"])
def test_table_tests_ignore_provider_and_profile(label, runner):
    qa = replace(_QA, profile=label, runners=(QaRunner(runner, "qa-env"),), lane_profiles=(_OTHER, _FAST))
    plan = replace(_PLAN, checks=_PLAN.checks[::-1], journeys=_PLAN.journeys[::-1])
    feature_map = replace(_MAP, journeys=_MAP.journeys[::-1])
    for checks, profile in [(("ac-3",), _OTHER), (("ac-2", "ac-1"), _FAST)]:
        result = select_qa_lane(qa, plan=plan, feature_map=feature_map, selected_checks=checks)
        assert result == LaneSelection(profile.lane, profile.id, False, "variant_selected", policy_identity(qa))


@pytest.mark.parametrize("qa", [None, replace(_QA, lane=None)])
def test_table_tests_require_a_default_lane(qa):
    with pytest.raises(TypeError):
        select_qa_lane(qa, plan=_PLAN, feature_map=_MAP, selected_checks=["ac-1"])
    with pytest.raises(TypeError):
        policy_identity(qa)


@pytest.mark.parametrize("reason,overrides", [
    *_FALLBACK_CASES,
    ("variant_selected", dict(selected_checks=["ac-1"])),
    ("variant_selected", dict(selected_checks=["ac-3"])),
])
def test_identity_controls_attached_and_bounded(reason, overrides):
    inputs = dict(qa=_QA, plan=_PLAN, feature_map=_MAP, selected_checks=("ac-1",)) | overrides
    result = select_qa_lane(**inputs)
    assert result.policy_identity == policy_identity(inputs["qa"])
    assert re.fullmatch(r"qa-lane-policy:v1:[0-9a-f]{16}", result.policy_identity)
    record = result.audit_record()
    assert set(record) == {"schema", "reason", "default", "policy", "lane"}
    assert record["schema"] == "qa-lane-audit/v1"
    assert record["reason"] == reason and reason in REASON_CODES
    assert record["default"] is (reason != "variant_selected")
    assert record["policy"] == result.policy_identity
    assert re.fullmatch(r"qa-lane:v1:[0-9a-f]{16}", record["lane"])
    kind = "default" if result.is_default else "variant"
    assert format_diagnostic(result) == (
        f"qa lane {kind} reason={reason} policy={result.policy_identity} lane={record['lane']}"
    )


@pytest.mark.parametrize("edit", [
    dict(boot="run-server"),
    dict(base_url="http://127.0.0.1:8080/changed"),
    dict(doctor=("health",)),
    dict(recover="restart"),
    dict(prerequisites=QaLanePrerequisites(executables=("node",))),
    dict(prerequisites=QaLanePrerequisites(boot_files=("start.sh",))),
])
def test_identity_controls_changes_with_requirements(edit):
    original = policy_identity(_QA)
    assert policy_identity(replace(_QA, lane=replace(_QA.lane, **edit))) != original
    changed = replace(_FAST, lane=replace(_FAST.lane, **edit))
    assert policy_identity(replace(_QA, lane_profiles=(changed, _OTHER))) != original


def test_identity_controls_policy_and_selected_lane():
    fast, other, full = [
        select_qa_lane(_QA, plan=_PLAN, feature_map=_MAP, selected_checks=[ac]).audit_record()
        for ac in ("ac-1", "ac-3", "ac-4")
    ]
    assert fast["policy"] == other["policy"] == full["policy"] == "qa-lane-policy:v1:55dca46193d8caed"
    assert fast["lane"] == "qa-lane:v1:b7485601e8c10219"
    assert other["lane"] == "qa-lane:v1:9de519987c9e097d"
    assert full["lane"] == "qa-lane:v1:f7d12703d4c4e9ae"
    for changed in (
        replace(_QA, verify="verify-other"),
        replace(_QA, lane_profiles=(_FAST,)),
        replace(_QA, lane_profiles=(replace(_FAST, id="renamed"), _OTHER)),
        replace(_QA, lane_profiles=(replace(_FAST, journeys=("j-a",)), _OTHER)),
    ):
        assert policy_identity(changed) != fast["policy"]


def test_identity_controls_stable_under_reordering():
    prereqs = {"executables": ["node", "bash"], "boot_files": ["z.sh", "a.sh"]}
    lane = _lane(doctor=["first", "second"], prerequisites=prereqs)
    reordered = {"prerequisites": {k: v[::-1] for k, v in prereqs.items()}, **_lane(), "doctor": lane["doctor"]}
    left = {"fast": _profile(("j-b", "j-a"), lane), "other": _profile(("j-c",))}
    right = {"other": _profile(("j-c",)), "fast": _profile(("j-a", "j-b"), reordered)}
    a, errors_a = parse_factory_md(qa_text(_qa_with_profiles(left, lane=lane)))
    b, errors_b = parse_factory_md(qa_text(_qa_with_profiles(right, lane=reordered)))
    assert errors_a == errors_b == []
    assert a and a.qa and b and b.qa
    identity = policy_identity(a.qa)
    assert identity == policy_identity(b.qa)
    fast, other = b.qa.lane_profiles
    unsorted = replace(b.qa, lane_profiles=(other, replace(fast, journeys=fast.journeys[::-1])))
    assert identity == policy_identity(unsorted)
    unrelated = replace(
        a.qa, profile="full-stack", gate="block", runners=(QaRunner("cursor-cloud", "another-env"),),
        evidence=replace(a.qa.evidence, video="always"),
    )
    assert identity == policy_identity(unrelated)
    assert identity != policy_identity(replace(a.qa, lane=replace(a.qa.lane, doctor=("second", "first"))))


def test_identity_controls_invalid_policy():
    invalid = replace(_QA, lane_profiles=(object(),))
    identity = policy_identity(invalid)
    assert identity == policy_identity(replace(_QA, lane_profiles=[]))
    assert identity != policy_identity(replace(_QA, lane_profiles=()))
    assert identity != policy_identity(replace(invalid, lane=replace(_QA.lane, boot="new")))


@pytest.mark.parametrize("qa,reason", [
    (replace(_QA, lane=replace(_QA.lane, boot={object(): "canary"})), "invalid_policy"),
    (replace(_QA, lane=replace(_QA.lane, prerequisites=None)), "invalid_policy"),
    (replace(_QA, verify={1: "canary", "two": "canary"}), "missing_binding"),
])
def test_identity_controls_malformed_inputs_keep_fallback(qa, reason):
    result = select_qa_lane(qa, plan=_PLAN, feature_map=_MAP, selected_checks=["ac-1"])
    assert result.audit_record()["reason"] == reason
    assert "canary" not in format_diagnostic(result)


@pytest.mark.parametrize("edit", [
    dict(reason="canary-reason"),
    dict(policy_identity="qa-lane-policy:v1:0123456789abcdef\ncanary-policy"),
    dict(policy_identity=None),
    dict(is_default="canary-default"),
])
def test_identity_controls_reject_unbounded_fields(edit):
    selection = select_qa_lane(_QA, plan=_PLAN, feature_map=_MAP, selected_checks=["ac-1"])
    forged = replace(selection, **edit)
    with pytest.raises(ValueError):
        forged.audit_record()
    with pytest.raises(ValueError):
        format_diagnostic(forged)


def test_identity_controls_no_leak(tmp_path):
    lane = _lane(
        boot="run canary-boot", base_url="https://canary-host.example/canary-path",
        doctor=["check canary-doctor"], recover="run canary-recover",
        prerequisites={"executables": ["canary-tool"], "boot_files": ["canary-script.sh"]},
    )
    journey = "canary-journey"
    verify = "verify-canary"
    raw = _qa_with_profiles(
        {"canary-profile": _profile((journey,), lane)},
        lane={**lane, "boot": "run canary-default"}, verify=verify,
        claude_cloud={"environment": "canary-env"},
    )
    config, findings = parse_factory_md(qa_text(raw))
    assert findings == [] and config and config.qa
    plan = QaPlan(verify, "b" * 40, (Journey(journey),), (QaCheck("ac-1", (journey,), "canary-check"),))
    features = FeatureMap(verify, "canary-skill", (FeatureJourney(journey, "canary-feature"),))
    for trusted in (True, False):
        result = select_qa_lane(config.qa, plan=plan, feature_map=features, selected_checks=["ac-1"], trusted=trusted)
        assert result.is_default is not trusted
        assert "canary" not in repr(result)
        assert "canary" not in repr(result.audit_record())
        assert "canary" not in format_diagnostic(result)
    lane["base_url"] = "https://canary-different.example"
    _assert_private_findings(tmp_path, raw, ["canary"])
