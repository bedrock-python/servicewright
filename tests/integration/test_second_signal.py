"""A second signal must end the process even when the event loop is stuck.

Real processes and real signals: an in-process test cannot block its own loop
and still observe the exit.
"""

from __future__ import annotations

import importlib.util
import signal
import subprocess
import sys
import time

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(sys.platform == "win32", reason="sends POSIX signals"),
]

_SERVICE = """
import logging, sys, time
from servicewright import AppSpec, DaemonEntrypoint, Service, run_sync
from servicewright.testing import FakeContainer, FakeSettings

loop, stuck_in = sys.argv[1:]
logging.basicConfig(level=logging.INFO, stream=sys.stdout)


class Stuck(DaemonEntrypoint):
    async def stop(self):
        while stuck_in == "logging":
            logging.info("x" * 4096)  # nobody reads the pipe: blocks once it is full
        time.sleep(30)


async def work(scope, stop):
    print("serving", flush=True)
    if stuck_in == "serve":
        time.sleep(30)
    await stop.wait()


spec = AppSpec(service_name="stuck", create_container=lambda settings: FakeContainer())
run_sync(Service(spec, entrypoints=[Stuck(work)]), FakeSettings(), loop=loop)
"""


@pytest.mark.parametrize("stuck_in", ["serve", "stop", "logging"])
@pytest.mark.parametrize(
    "loop",
    [
        "asyncio",
        pytest.param(
            "uvloop",
            marks=pytest.mark.skipif(importlib.util.find_spec("uvloop") is None, reason="requires uvloop"),
        ),
    ],
)
def test__second_sigterm__loop_blocked__exits_at_once(loop: str, stuck_in: str) -> None:
    # Arrange
    command = [sys.executable, "-c", _SERVICE, loop, stuck_in]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:  # noqa: S603 - our own script
        try:
            assert process.stdout is not None
            while process.stdout.readline().strip() != b"serving":
                pass
            process.send_signal(signal.SIGTERM)
            time.sleep(0.5)  # into the blocked call

            # Act
            process.send_signal(signal.SIGTERM)
            exit_code = process.wait(timeout=5.0)
        finally:
            process.kill()

    # Assert
    assert exit_code == 128 + signal.SIGTERM
