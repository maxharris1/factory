import pytest

from lib.security_scan import SURFACES, sensitive_surfaces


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
