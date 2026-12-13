from __future__ import annotations

import re
from pathlib import Path

from lib.pstack_pin import ROOT

_SHA = re.compile(r"[0-9a-f]{40}")


def checkout_sha(root: Path = ROOT, ref: str = "HEAD") -> str | None:
    """The full sha a ref of the checkout names, read from .git without running git."""
    try:
        git = root / ".git"
        if git.is_file():
            text = git.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return None
            git = (root / text.split(":", 1)[1].strip()).resolve()
        common = git
        if (git / "commondir").is_file():
            common = (git / (git / "commondir").read_text(encoding="utf-8").strip()).resolve()
        sha = ref
        if ref == "HEAD":
            sha = (git / "HEAD").read_text(encoding="utf-8").strip()
            if sha.startswith("ref: "):
                ref = sha[5:].strip()
        if not _SHA.fullmatch(sha):
            sha = ""
            for base in (git, common):
                if (base / ref).is_file():
                    sha = (base / ref).read_text(encoding="utf-8").strip()
                    break
            else:
                packed = common / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8").splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref:
                            sha = parts[0]
                            break
        if _SHA.fullmatch(sha):
            return sha
    except (OSError, UnicodeDecodeError):
        pass
    return None
