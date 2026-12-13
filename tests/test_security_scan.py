import json
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from typing import get_args
from unittest.mock import Mock
from urllib.error import URLError

import pytest

from lib.poll_source import HTTPResult, PollSourceError
from lib.security_scan import (
    MAX_FINDINGS,
    SURFACES,
    Category,
    Failed,
    Finding,
    Rejected,
    ScanInput,
    ScanOk,
    ScanResult,
    SecurityScanConfig,
    Severity,
    build_messages,
    capped_input,
    messages_from,
    parse_findings,
    scan,
    sensitive_surfaces,
)


def _diff(path: str, *lines: str) -> str:
    body = "\n".join(lines)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,1 +1,{len(lines)} @@\n context\n{body}\n"
    )


@pytest.mark.parametrize(
    ("changed", "diff", "expected"),
    [
        (["lib/auth.py"], None, ("auth",)),
        (["lib/oauth_client.py"], None, ("auth",)),
        (["lib/x.py"], _diff("lib/x.py", "+    if not hmac.compare_digest(sig, want):"), ("auth",)),
        (["db/migrations/0003_add.sql"], None, ("sql-rls",)),
        (["lib/x.py"], _diff("lib/x.py", "+ALTER TABLE t ENABLE ROW LEVEL SECURITY;"), ("sql-rls",)),
        (["lib/x.py"], _diff("lib/x.py", "+    conn.execute(f\"DELETE FROM jobs WHERE id={i}\")"), ("sql-rls",)),
        (["lib/ssh_helper.py"], None, ("subprocess-ssh",)),
        (["lib/x.py"], _diff("lib/x.py", "+    subprocess.run(cmd, shell=True)"), ("subprocess-ssh",)),
        (["lib/webhook_server.py"], None, ("http-webhook",)),
        (["lib/x.py"], _diff("lib/x.py", "+    def do_POST(self):"), ("http-webhook",)),
        (["lib/x.py"], _diff("lib/x.py", "+    with open(path, 'w') as fh:"), ("file-io",)),
        (["lib/x.py"], _diff("lib/x.py", "+    shutil.rmtree(scratch)"), ("file-io",)),
        ([".env.example"], None, ("secrets-env",)),
        (["lib/account_vault.py"], None, ("secrets-env",)),
        (["lib/x.py"], _diff("lib/x.py", '+    key = os.environ["API_KEY"]'), ("secrets-env",)),
        ([".github/workflows/ci.yml"], None, ("ci-workflow",)),
        (
            [".github/workflows/ci.yml"],
            _diff(".github/workflows/ci.yml", "+      run: echo ${{ secrets.TOKEN }}"),
            ("secrets-env", "ci-workflow"),
        ),
    ],
)
def test_sensitive_surfaces_tags(changed, diff, expected):
    assert sensitive_surfaces(changed, diff) == expected


def test_sensitive_surfaces_orders_and_dedupes():
    diff = _diff(
        "lib/x.py",
        "+    shutil.copy(a, b)",
        "+    subprocess.run(['ssh', host])",
        "+    token = os.getenv('T')",
        "+    open(p).read()",
    )
    got = sensitive_surfaces(["lib/x.py", ".github/workflows/a.yml", "lib/login.py"], diff)
    assert got == ("auth", "subprocess-ssh", "file-io", "secrets-env", "ci-workflow")
    assert list(got) == [s for s in SURFACES if s in got]


def test_sensitive_surfaces_scans_removed_lines():
    assert sensitive_surfaces(["lib/x.py"], _diff("lib/x.py", "-    if not hmac.compare_digest(a, b):")) == ("auth",)


def test_sensitive_surfaces_ties_hunks_to_their_file():
    diff = _diff("tests/test_x.py", "+    subprocess.run(cmd)") + _diff("lib/x.py", "+    shutil.copy(a, b)")
    assert sensitive_surfaces(["tests/test_x.py", "lib/x.py"], diff) == ("file-io",)


def test_sensitive_surfaces_deleted_file_uses_old_path():
    diff = "--- a/lib/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-subprocess.run(cmd)\n"
    assert sensitive_surfaces(["lib/x.py"], diff) == ("subprocess-ssh",)


@pytest.mark.parametrize(
    ("changed", "diff"),
    [
        (["README.md", "docs/x.md"], _diff("docs/x.md", "+Run `subprocess.run` with `os.environ` set.")),
        (["web/app.css"], _diff("web/app.css", "+.login { color: red; }")),
        (["tests/test_x.py"], _diff("tests/test_x.py", "+    subprocess.run(cmd, shell=True)", "+    open(p)")),
        (["web/auth.test.ts"], None),
        (["lib/format.py"], _diff("lib/format.py", "+    return f'{author}: {title}'", "+    x = urlparse_like(y)")),
        (["lib/author.py"], None),
        ([], None),
    ],
)
def test_sensitive_surfaces_benign(changed, diff):
    assert sensitive_surfaces(changed, diff) == ()


@pytest.mark.parametrize(
    "path",
    ["lib/authorization.py", "lib/oauth2.py", "lib/authorize.py", "lib/authz.py", "lib/auth_v2.py",
     "web/useAuth.ts", "ui/LoginForm.tsx", "lib/logins.py", "lib/session2.py", "lib/sign_in.py",
     "src/AUTHORIZATION.ts", "lib/AUTHORIZE.py", "src/Authorization.ts", "src/OAUTHORIZE.ts", "web/AuthorizeForm.tsx"],
)
def test_sensitive_surfaces_auth_paths(path):
    assert sensitive_surfaces([path]) == ("auth",)


@pytest.mark.parametrize("path", ["lib/author.py", "lib/authors.py", "web/AuthorList.tsx", "lib/authorship.py", "lib/AUTHORS.py", "web/AUTHOR_LIST.tsx"])
def test_sensitive_surfaces_author_paths_are_not_auth(path):
    assert sensitive_surfaces([path]) == ()


@pytest.mark.parametrize(
    "line",
    [
        "+    fd = os.open(path, os.O_RDONLY)",
        '+    handle = path.open("rb")',
        '+    with lock.open("a+", encoding="utf-8") as handle:',
        '+    with path.open(encoding="utf-8") as handle:',
        '+    with os.fdopen(fd, "wb") as handle:',
        "+    with io.open(p) as handle:",
        "+    with tokenize.open(path) as handle:",
        "+    with Path(filename).open() as stream: pass",
        "+    with Path(filename).open(mode) as stream: pass",
        "+    with pathlib.Path(os.path.join(root, name)).open(mode) as stream: pass",
        "+    with path.open() as stream: pass",
    ],
)
def test_sensitive_surfaces_file_opens(line):
    assert sensitive_surfaces(["lib/x.py"], _diff("lib/x.py", line)) == ("file-io",)


@pytest.mark.parametrize(
    "line",
    ["+    with opener.open(request, timeout=5) as response:", "+    webbrowser.open(url)", "+    opener.open(req)"],
)
def test_sensitive_surfaces_url_opener_is_not_file_io(line):
    assert sensitive_surfaces(["lib/x.py"], _diff("lib/x.py", line)) == ()


def _git_diff(tmp_path, edits):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    for path in edits:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("x = 1\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    for path, added in edits.items():
        with (tmp_path / path).open("a", encoding="utf-8") as stream:
            stream.write(added + "\n")
    return git("-c", "core.quotePath=true", "diff")


def test_sensitive_surfaces_reads_quoted_git_paths(tmp_path):
    diff = _git_diff(tmp_path, {"lib/café.py": "with open(path) as stream: pass"})
    assert '"b/lib/caf\\303\\251.py"' in diff
    assert sensitive_surfaces(["lib/café.py"], diff) == ("file-io",)


def test_sensitive_surfaces_quoted_doc_hunk_is_not_charged_to_previous_file(tmp_path):
    diff = _git_diff(tmp_path, {"app.py": "y = 2", "docs/résumé.md": "Run `subprocess.run(cmd)`."})
    assert diff.index("app.py") < diff.index("docs/r")
    assert sensitive_surfaces(["app.py", "docs/résumé.md"], diff) == ()


def test_sensitive_surfaces_unparsed_header_does_not_inherit_previous_file():
    diff = _diff("lib/x.py", "+y = 2") + 'diff --git "a/q" "b/q"\n--- odd\n+++ odd\n@@ -1 +1,2 @@\n+subprocess.run(cmd)\n'
    assert sensitive_surfaces(["lib/x.py"], diff) == ()


@pytest.mark.parametrize(
    "path",
    ["ui/__tests__/login.tsx", "ui/__mocks__/auth.ts", "spec/login_spec.rb", "lib/conftest.py", "ui/login.test.mjs"],
)
def test_sensitive_surfaces_test_only_paths_are_benign(path):
    diff = _diff(path, "+it('renders', () => expect(form).toBeDefined())", "+subprocess.run(cmd)")
    assert sensitive_surfaces([path], diff) == ()


@pytest.mark.parametrize("call", ["Path(filename).open()", "Path(filename).open(mode)"])
def test_sensitive_surfaces_path_open_in_git_diff(tmp_path, call):
    diff = _git_diff(tmp_path, {"lib/report.py": f"from pathlib import Path\nwith {call} as stream: pass"})
    assert sensitive_surfaces(["lib/report.py"], diff) == ("file-io",)


@pytest.mark.parametrize("call", ["window.open()", "window.open(url)"])
def test_sensitive_surfaces_browser_window_open_is_not_file_io(tmp_path, call):
    diff = _git_diff(tmp_path, {"web/preview.ts": f"function preview() {{\n  const popup = {call};\n}}"})
    assert sensitive_surfaces(["web/preview.ts"], diff) == ()


def _finding(**overrides: object) -> dict[str, object]:
    return {
        "severity": "high",
        "category": "injection",
        "file": "lib/db.py",
        "summary": "SQL built from request input.",
        "evidence": 'conn.execute(f"SELECT * FROM t WHERE id={uid}")',
        **overrides,
    }


def _payload(status: str = "findings", findings: Sequence[object] | None = None, **extra: object) -> str:
    return json.dumps({"status": status, "findings": [_finding()] if findings is None else list(findings), **extra})


def test_parse_findings_accepts_clean() -> None:
    assert parse_findings('{"status": "clean", "findings": []}') == ScanResult(status="clean", findings=())


def test_parse_findings_accepts_findings_plain_and_fenced() -> None:
    expected = ScanResult(
        status="findings",
        findings=(
            Finding(
                severity="high",
                category="injection",
                file="lib/db.py",
                summary="SQL built from request input.",
                evidence='conn.execute(f"SELECT * FROM t WHERE id={uid}")',
            ),
        ),
    )
    assert parse_findings(_payload()) == expected
    assert parse_findings(f"```json\n{_payload()}\n```") == expected
    assert parse_findings(f"  ```\n{_payload()}\n```\n") == expected


@pytest.mark.parametrize("status", ["clean", "findings"])
@pytest.mark.parametrize(
    "wrap",
    [
        "```json\r\n{}\r\n```",
        "```\r\n{}\r\n```",
        "```json \r\n{}\r\n```\r\n",
        "\r\n```json\r\n{}\n```",
        "```json\n{}\r\n```",
        " \t\r\n{}\r\n\t ",
    ],
)
def test_parse_findings_accepts_crlf_and_json_whitespace(status: str, wrap: str) -> None:
    payload = _payload(status, None if status == "findings" else [])
    expected = parse_findings(payload)
    assert isinstance(expected, ScanResult)
    assert parse_findings(wrap.replace("{}", payload)) == expected


@pytest.mark.parametrize("pad", ["\x0c", "\x0b", "\x1c", "\x85", "\xa0", "\u2028", "\u3000"])
@pytest.mark.parametrize("fenced", [False, True])
@pytest.mark.parametrize("side", ["before", "after"])
def test_parse_findings_rejects_non_json_whitespace_around_payload(pad: str, fenced: bool, side: str) -> None:
    body = '{"status":"clean","findings":[]}'
    text = f"```json\n{body}\n```" if fenced else body
    raw = pad + text if side == "before" else text + pad
    assert parse_findings(raw) == Rejected("not-json")


@pytest.mark.parametrize("severity", get_args(Severity))
@pytest.mark.parametrize("category", get_args(Category))
def test_parse_findings_keeps_enum_literals(severity: str, category: str) -> None:
    result = parse_findings(_payload(findings=[_finding(severity=severity, category=category)]))
    assert isinstance(result, ScanResult)
    assert (result.findings[0].severity, result.findings[0].category) == (severity, category)


def test_parse_findings_redacts_accepted_strings() -> None:
    token = "ghp_" + "a" * 36
    url = "https://scan.internal.example/v1"
    result = parse_findings(
        _payload(findings=[_finding(file=f"lib/{token}.py", summary=f"posts to {url}", evidence=f"key = '{token}'")])
    )
    assert isinstance(result, ScanResult)
    finding = result.findings[0]
    assert token not in finding.file + finding.evidence
    assert url not in finding.summary
    assert "[redacted" in finding.evidence


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("not json", "not-json"),
        ('{"status": "clean", "findings": [], "x": NaN}', "not-json"),
        ("[]", "not-json"),
        ("", "not-json"),
        ('{"status": "clean", "status": "clean", "findings": []}', "duplicate-key"),
        (_payload(extra="x"), "unknown-key"),
        (_payload(findings=[_finding(cwe="CWE-89")]), "unknown-key"),
        ('{"status": "clean"}', "missing-key"),
        (_payload(findings=[{k: v for k, v in _finding().items() if k != "evidence"}]), "missing-key"),
        (_payload(status="dirty"), "bad-enum"),
        (_payload(findings=[_finding(severity="urgent")]), "bad-enum"),
        (_payload(findings=[_finding(category="xss")]), "bad-enum"),
        (_payload(findings=[_finding(severity="High")]), "bad-enum"),
        ('{"status": "findings", "findings": {}}', "wrong-type"),
        (_payload(findings=["nope"]), "wrong-type"),
        (_payload(findings=[_finding(summary=3)]), "wrong-type"),
        (_payload(findings=[_finding(severity=1)]), "wrong-type"),
        ('{"status": null, "findings": []}', "wrong-type"),
        (_payload(findings=[_finding(summary="bell\x07")]), "control"),
        (_payload(findings=[_finding(evidence="a‮b")]), "control"),
        (_payload(findings=[_finding(file="lib/⁦x.py")]), "control"),
        (_payload(findings=[_finding(summary="   ")]), "empty"),
        (_payload(findings=[_finding(evidence="")]), "empty"),
        (_payload(findings=[_finding(file="a" * 301)]), "oversize"),
        (_payload(findings=[_finding(summary="s" * 301)]), "oversize"),
        (_payload(findings=[_finding(evidence="e" * 1001)]), "oversize"),
        (_payload(findings=[_finding()] * (MAX_FINDINGS + 1)), "finding-count"),
        (_payload(status="clean"), "status-mismatch"),
        (_payload(status="findings", findings=[]), "status-mismatch"),
    ],
)
def test_parse_findings_rejects(raw: str, reason: str) -> None:
    assert parse_findings(raw) == Rejected(reason)


def test_parse_findings_accepts_max_findings() -> None:
    result = parse_findings(_payload(findings=[_finding()] * MAX_FINDINGS))
    assert isinstance(result, ScanResult)
    assert len(result.findings) == MAX_FINDINGS


CHANGE = ScanInput("org/repo", "Update login", ("lib/login.py",), "+check_password(user)", ("auth",))
CONFIG = SecurityScanConfig("https://scan.internal.example/v1/chat/completions", "mockPrivateKey", "audit", 7)


def test_build_messages_redacts_before_truncating_and_fences_diff() -> None:
    token = "ghp_" + "a" * 36
    key = "sk-" + "b" * 32
    change = ScanInput(
        f"org/{token}",
        "t" * 190 + " " + key,
        (f"lib/{key}.py",),
        f"+send('{token}', 'https://private.example/api')\n````\n+check()",
        ("auth", "http-webhook"),
    )
    system, user = build_messages(change)
    assert system["role"] == "system" and user["role"] == "user"
    assert system == build_messages(CHANGE)[0]
    for secret in ("ghp_", "sk-b", "private.example"):
        assert secret not in system["content"] + user["content"]
    assert "org/[redacted" in user["content"] and "lib/[redacted" in user["content"]
    assert "auth" in user["content"] and "http-webhook" in user["content"]
    assert "`````diff\n+send" in user["content"] and user["content"].endswith("+check()\n`````")


def test_build_messages_redacts_token_crossing_diff_cap() -> None:
    diff = "+abc\n" * 11_998 + "ghp_" + "a" * 36
    _, user = build_messages(replace(CHANGE, diff_text=diff))
    assert "ghp_" not in user["content"]
    assert "[redacted" in user["content"]


def test_capped_input_round_trip_preserves_truncation_markers() -> None:
    change = replace(
        CHANGE,
        changed_files=tuple(f"lib/{i}.py" for i in range(203)),
        diff_text="+abc\n" * 11_998 + "ghp_" + "a" * 36,
    )
    stored = json.loads(json.dumps(capped_input(change)))
    messages = messages_from(stored, change.surfaces)
    assert messages == build_messages(change)
    content = messages[1]["content"]
    assert "ghp_" not in content
    assert content.count("[truncated ") == 1
    assert content.count("[+3 more files]") == 1


def test_build_messages_caps() -> None:
    paths = ("p" * 301,) + tuple(f"lib/{i}.py" for i in range(1, 500))
    change = ScanInput("r" * 210, "t" * 201, paths, "+abc\n" * 40_000, ("auth",) * 500)
    messages = build_messages(change)
    assert messages == build_messages(change)
    content = messages[1]["content"]
    assert "r" * 200 + "\n[truncated 10 chars]" in content
    assert "t" * 200 + "\n[truncated 1 chars]" in content
    assert "p" * 300 + "\n[truncated 1 chars]" in content
    assert "lib/199.py" in content and "lib/200.py" not in content
    assert "[+300 more files]" in content and content.count("auth") == 1
    assert content.split("````diff\n")[1] == "+abc\n" * 12_000 + "\n[truncated 140000 chars]\n````"


def _envelope(content: object) -> str:
    return json.dumps({"choices": [{"message": {"content": content}}]})


def test_scan_sends_redacted_request_and_parses_findings() -> None:
    token = "ghp_" + "a" * 36
    change = replace(CHANGE, diff_text=f"+send('{token}')")
    send = Mock(return_value=HTTPResult(200, _envelope(_payload())))
    result = scan(CONFIG, change, send)
    assert isinstance(result, ScanOk) and result.result == parse_findings(_payload())
    send.assert_called_once()
    url, headers, data, timeout = send.call_args.args
    assert url == CONFIG.endpoint and timeout == 7.0
    assert headers == {"Authorization": f"Bearer {CONFIG.api_key}", "Content-Type": "application/json"}
    assert json.loads(data) == {
        "model": CONFIG.model,
        "temperature": 0,
        "max_tokens": 2000,
        "messages": list(build_messages(change)),
    }
    assert token.encode() not in data and CONFIG.api_key.encode() not in data
    assert CONFIG.api_key not in repr(CONFIG)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (HTTPResult(200, _envelope(_payload("clean", []))), ScanOk(ScanResult("clean", ()))),
        (HTTPResult(200, _envelope("garbage")), Rejected("not-json")),
        (HTTPResult(500, CONFIG.api_key), Failed("http-500")),
        (HTTPResult(200, CONFIG.endpoint), Failed("bad-response")),
        (HTTPResult(200, '{"choices":[]}'), Failed("bad-response")),
        (HTTPResult(200, _envelope(None)), Failed("bad-response")),
        (Mock(status=CONFIG.api_key), Failed("bad-response")),
    ],
)
def test_scan_response(response, expected) -> None:
    assert scan(CONFIG, CHANGE, Mock(return_value=response)) == expected


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TimeoutError(CONFIG.endpoint), "timeout"),
        (URLError(TimeoutError(CONFIG.api_key)), "timeout"),
        (URLError(f"connect {CONFIG.endpoint} failed"), "URLError"),
        (OSError(CONFIG.api_key), "OSError"),
        (type(CONFIG.api_key, (Exception,), {})(), "transport"),
    ],
)
def test_scan_transport_failure(error, reason) -> None:
    assert scan(CONFIG, CHANGE, Mock(side_effect=error)) == Failed(reason)


def test_scan_default_transport(monkeypatch) -> None:
    post = Mock(side_effect=PollSourceError("Linear request failed: URLError"))
    monkeypatch.setattr("lib.poll_source.post_json", post)
    assert scan(CONFIG, CHANGE) == Failed("URLError")
    post.assert_called_once()


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        (replace(CONFIG, endpoint=" "), "disabled"),
        (replace(CONFIG, api_key=" "), "disabled"),
        *[(replace(CONFIG, api_key="key" + ch), "bad-api-key") for ch in "\r\n\x00"],
    ],
)
def test_scan_skips_invalid_config(config, reason) -> None:
    send = Mock()
    assert scan(config, CHANGE, send) == Failed(reason)
    send.assert_not_called()
