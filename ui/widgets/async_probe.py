#!/usr/bin/env python3
"""Run a connection probe off the GUI thread and report it back.

Probing a mail server means a TCP connect, a TLS handshake and a login, which
on an unreachable host costs the full timeout. Done on the GUI thread the
window freezes for that long and Windows paints it "not responding", so every
probe button in this app goes through here.

Used by the Company tab (SMTP and IMAP for one firm), by Settings ▸
Delivery (Amazon SES for the whole app) and, with no button at all, by the
startup warm-up that fills the SES identity cache.
"""

from __future__ import annotations

from typing import Callable, Optional

from workers.async_runner import AsyncRunner

__all__ = ["start_probe"]


def start_probe(
    parent,
    button: Optional[object],
    work: Callable[[], object],
    show: Callable[[object], None],
    keep: set,
) -> None:
    """Run *work* in the thread pool and hand its result to *show*.

    Args:
        parent: Qt parent for the runner.
        button: Disabled while the probe is in flight. A second click would
            queue a second probe onto the same signal and report twice. May
            be None for a probe nobody started by clicking — the startup
            warm-up has no button to grey out.
        work: Callable run off the GUI thread. **Must not raise** —
            ``AsyncRunner`` swallows exceptions and emits nothing, which would
            leave the user with a button that does nothing at all. The probe
            functions in ``workers.mailbox_probe_worker`` guarantee this.
        show: Called on the GUI thread with whatever *work* returned.
        keep: Set the runner is held in until it answers. A runner that goes
            out of scope takes its pending signal with it, and the result
            never arrives.
    """
    runner = AsyncRunner(parent)
    if button is not None:
        button.setEnabled(False)

    def _done(result):
        if button is not None:
            button.setEnabled(True)
        keep.discard(runner)
        show(result)

    runner.result.connect(_done)
    keep.add(runner)
    runner.run(work)
