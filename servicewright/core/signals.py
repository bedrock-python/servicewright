"""OS signal handling for graceful shutdown (win32-safe)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import threading
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

logger = logging.getLogger(__name__)

# Conventional base for signal-terminated exit codes (128 + signum).
SIGNAL_EXIT_CODE_BASE = 128

# How long the escalation waits for its own log line.
_LAST_LOG_TIMEOUT_SECONDS = 0.5

_HANDLED_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _force_exit(signum: int) -> None:  # pragma: no cover - terminates the process
    """Terminate the process immediately, skipping every remaining cleanup step.

    Isolated in its own function so tests can substitute it: by definition it
    never returns, and it deliberately bypasses ``atexit``/``finally`` handlers
    because the reason to call it is that one of them is stuck.
    """
    os._exit(SIGNAL_EXIT_CODE_BASE + signum)


def _exit_now(signum: int) -> None:
    """Log the escalation and terminate, whatever state the process is in.

    The log call gets its own thread and a short limit: what the process is stuck
    in may be the logging itself, a full stdout pipe for example, and a handler
    that waits for it (or raises on the reentrant write) would never exit.
    """
    try:
        log = threading.Thread(
            target=logger.warning,
            args=("Second shutdown signal received; exiting immediately",),
            kwargs={"extra": {"signal": signum, "exit_code": SIGNAL_EXIT_CODE_BASE + signum}},
            daemon=True,
        )
        log.start()
        log.join(_LAST_LOG_TIMEOUT_SECONDS)
    finally:
        _force_exit(signum)


def install_signal_handlers(stop_event: asyncio.Event) -> Callable[[], None]:
    """Install SIGINT/SIGTERM handlers and return a callable that removes them.

    The first signal requests a graceful shutdown by setting ``stop_event``. A
    second signal escalates to an immediate ``128 + signum`` exit: cleanup can
    hang (a dead connection pool, a stuck ``stop()``), and an operator pressing
    Ctrl+C twice is asking for the process to die now rather than to re-set an
    event that is already set. The escalation does not need the event loop, so it
    works while a synchronous call keeps the loop from running.

    Installing is best-effort: a failure to register is swallowed so the process
    still runs where signal handling is unavailable (e.g. a non-main thread). On
    Unix the asyncio loop handler is preferred with a ``signal.signal`` fallback;
    on Windows and on that fallback, ``signal.signal`` schedules the event onto the
    loop thread-safely, so an idle loop wakes up at once.

    Args:
        stop_event: Event that is set when the first shutdown signal arrives.

    Returns:
        An idempotent callable that restores the previous handlers. Call it once
        the run-loop is over — otherwise the handlers outlive the event loop and
        (on Windows and on the ``signal.signal`` fallback path) keep swallowing
        Ctrl+C for the rest of the process.
    """
    loop = asyncio.get_running_loop()
    received = False  # set by the signal itself
    signalled = False  # set on the loop
    removers: list[Callable[[], None]] = []

    def request_stop(signum: int) -> None:
        nonlocal signalled
        if signalled:
            _exit_now(signum)
            return
        signalled = True
        logger.info("Shutdown signal received", extra={"signal": signum})
        stop_event.set()

    def escalate(signum: int, _frame: FrameType | None) -> bool:
        # Python runs a ``signal.signal`` handler in the main thread between two
        # bytecodes, so it gets through when the loop does not: the reason for a
        # second signal is usually that the loop is no longer making progress.
        nonlocal received
        if received:
            _exit_now(signum)
            return True
        received = True
        return False

    def module_handler(signum: int, frame: FrameType | None) -> None:
        # Runs outside the loop's callbacks: setting the event here would only queue
        # its waiters, and an idle loop would not see them until its selector timed
        # out. ``call_soon_threadsafe`` wakes the loop.
        if escalate(signum, frame):
            return
        with contextlib.suppress(RuntimeError, ValueError):
            if not loop.is_closed():
                loop.call_soon_threadsafe(request_stop, signum)

    if sys.platform != "win32":
        for sig in _HANDLED_SIGNALS:
            try:
                loop.add_signal_handler(sig, partial(request_stop, int(sig)))
            except (RuntimeError, ValueError, NotImplementedError):
                _register(sig, module_handler, removers)
            else:
                removers.append(partial(_remove_loop_handler, loop, sig))
                # The loop learns about a signal from its wakeup descriptor and
                # leaves a no-op as the Python-level handler. Use that slot.
                with contextlib.suppress(RuntimeError, ValueError, OSError):
                    signal.signal(sig, escalate)
                    # signal() switched off the restart of system calls the loop had asked for.
                    signal.siginterrupt(sig, False)
    else:
        for sig in _HANDLED_SIGNALS:
            _register(sig, module_handler, removers)

    def uninstall() -> None:
        while removers:
            with contextlib.suppress(Exception):
                removers.pop()()

    return uninstall


def _register(
    sig: signal.Signals,
    handler: Callable[[int, FrameType | None], None],
    removers: list[Callable[[], None]],
) -> None:
    """Install a ``signal.signal`` handler, recording how to restore the old one."""
    try:
        previous = signal.getsignal(sig)
        signal.signal(sig, handler)
    except (RuntimeError, ValueError, OSError):
        return
    removers.append(partial(_restore_handler, sig, previous))


def _restore_handler(sig: signal.Signals, previous: object) -> None:
    if previous is None:  # pragma: no cover - only for handlers set outside Python
        return
    signal.signal(sig, previous)  # type: ignore[arg-type]


def _remove_loop_handler(loop: asyncio.AbstractEventLoop, sig: signal.Signals) -> None:
    if loop.is_closed():
        return
    loop.remove_signal_handler(sig)
