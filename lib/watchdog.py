"""systemd's watchdog for `orch poll`: a beat at each step a poll cycle finishes.

deploy/orch-poll.service sets WatchdogSec: systemd ends the poller with
SIGABRT, and Restart=on-failure starts it again, once that long passes with
no beat. A beat is sent only by the thread that polls, or by one reading for
it (join_cycle), right after a phase, a ticket or an outside call returned.
Never beat from a timer: it would go on beating for a poller that hangs.

A caller that is not the watched poller's, or a poller systemd does not
watch, beats into nothing.
"""

from __future__ import annotations

import faulthandler
import os
import socket
import threading
from collections.abc import MutableMapping

_NAMES = ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")
_address: str | None = None
_thread = threading.local()


def arm(environ: MutableMapping[str, str] = os.environ) -> bool:
    """Beat from this thread on when systemd watches this process.

    Takes systemd's names out of environ, so no child the poller starts can
    reach its socket or take itself for the watched process.
    """
    global _address
    address, limit, pid = (environ.pop(name, "") for name in _NAMES)
    watched = bool(address and limit) and pid in ("", str(os.getpid()))
    _address = address if watched else None
    if watched:
        faulthandler.enable()  # SIGABRT writes to the log where the poller hung
        join_cycle()
        beat()
    return watched


def join_cycle() -> None:
    """This thread's work is the poll cycle's: its beats count."""
    _thread.joined = True


def beat() -> None:
    if _address is None or not getattr(_thread, "joined", False):
        return
    name = "\0" + _address[1:] if _address.startswith("@") else _address
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as out:
            out.setblocking(False)
            out.sendto(b"WATCHDOG=1", name)
    except OSError:
        pass  # the next step beats again
