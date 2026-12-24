"""Exercise a real private terminal against a local stub, without any Grok login."""
from pathlib import Path
import shutil

import pytest

from lib.qa_runners import LaunchFailed, grok_composer as composer
from lib.qa_runners.grok_cli_send import SendCommand

_FAKE = r"""#!/usr/bin/python3
import os,sys,tty,termios
from pathlib import Path
assert sys.argv[1:] == ["--model", "grok-4.7", "--no-memory"]
assert "UNRELATED" not in os.environ
tty.setraw(0)
print("Grok 4.7 (high) · auto-review\r\nLocal", flush=True)
assert os.read(0,1)==b"&"
print("\x1b[2J\x1b[H" + os.environ["LABEL"] + "\r\nShift+Tab:mode │ Ctrl+x:shortcuts", flush=True)
buf=b""
while True:
    chunk=os.read(0,4096)
    if b"\r" in chunk:
        assert chunk == b"\r"
        break
    assert b"\n" not in chunk
    buf+=chunk
    if b" End of assignment " in buf and len(buf.split(b" End of assignment ")[-1])==20:
        print(buf[-20:].decode(), flush=True)
assert Path("reserved").exists()
assert b"PRIVATE-VALUE" in buf
print("\r\nhttps://cursor.com/agents/bc-abc123\r\n", flush=True)
"""


def test_composer_escapes_terminal_controls():
    data = composer._message(b"line1\n\r\x1b[201~\x03\tPRIVATE", b"tag")
    assert data.isascii() and min(data) >= 32
    assert data.endswith(b"tag")
    with pytest.raises(LaunchFailed):
        composer._message(b"x" * 262144, b"tag")


@pytest.mark.parametrize("label", [
    "Send to cloud agent", "Sign in to continue", "Send to cloud agent [Pasted text]",
    "Do you trust the contents of this directory?",
])
def test_private_terminal(tmp_path: Path, monkeypatch, label):
    tmux = shutil.which("tmux")
    if tmux is None:
        pytest.skip("integration needs tmux")
    monkeypatch.setattr(composer, "_TMUX", tmux)
    monkeypatch.setenv("UNRELATED", "do not inherit")
    fake = tmp_path / "fake"
    fake.write_text(_FAKE)
    fake.chmod(0o700)
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "LABEL": label}
    command = SendCommand((str(fake),), str(tmp_path), env, b"PRIVATE-VALUE\n" * 2500)
    reserved = tmp_path / "reserved"

    def reserve():
        reserved.touch(exist_ok=False)

    if label != "Send to cloud agent":
        with pytest.raises(LaunchFailed, match="prompt" if "[Pasted" not in label else "ambiguous"):
            composer.submit(command, reserve=reserve, timeout=6)
        assert not reserved.exists()
    else:
        assert composer.check_composer(command) == "composer-visible"
        assert not reserved.exists()
        assert composer.submit(command, reserve=reserve, timeout=6) == "bc-abc123"
        assert reserved.exists()


def test_welcome_needs_local_pinned_model_and_no_pending_input():
    welcome = "Grok 4.7 (high) · auto-review\nLocal".encode()
    assert composer._local_ready(welcome)
    assert not composer._local_ready(b"Enter :send Ctrl+x :shortcuts")
    assert not composer._local_ready(welcome.replace(b"4.7", b"4.6"))
    assert not composer._local_ready(welcome.replace(b"Local", b"Cloud"))
    for prompt in (b"Do you trust the contents of this directory?", b"Sign in to continue"):
        with pytest.raises(LaunchFailed, match="prompt"):
            composer._local_ready(welcome + b"\n" + prompt)
    for existing in (b"Send to cloud agent", b"[Pasted text]", b"https://cursor.com/agents/bc-ab"):
        with pytest.raises(LaunchFailed, match="ambiguous"):
            composer._local_ready(welcome + b"\n" + existing)
