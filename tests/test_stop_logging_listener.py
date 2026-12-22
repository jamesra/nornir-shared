"""StopMultiprocessLoggingListener returns, and the process exits, even when a killed worker left the queue's write lock held."""
import subprocess
import sys
import textwrap

import pytest

_HOLDS_WLOCK = pytest.mark.skipif(sys.platform == "win32", reason="CPython sets multiprocessing.Queue._wlock to None on Windows (pipe writes are atomic there), so the test cannot hold the write lock")

SCRIPT = textwrap.dedent("""
    import logging, logging.handlers, multiprocessing
    from nornir_shared import misc

    q = multiprocessing.Queue(-1)
    listener = logging.handlers.QueueListener(q, logging.StreamHandler())
    listener.start()
    misc._multiprocess_logging_queue = q
    misc._multiprocess_logging_listener = listener
    if {hold}:
        q._wlock.acquire()  # what a pool worker killed mid-write leaves behind
    misc.LOGGING_LISTENER_STOP_TIMEOUT_S = 2.0
    misc.StopMultiprocessLoggingListener()
    print("stopped", flush=True)
""")


def _run(hold: bool) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", SCRIPT.format(hold=hold)], capture_output=True, text=True, timeout=60)


def test_a_healthy_listener_stops_without_a_warning() -> None:
    """Nothing holds the write lock: the sentinel arrives, the listener stops, and nothing is abandoned."""
    result = _run(hold=False)
    assert result.returncode == 0
    assert "stopped" in result.stdout
    assert "abandoning" not in result.stderr


@_HOLDS_WLOCK
def test_a_held_write_lock_does_not_hang_the_stop_or_the_exit() -> None:
    """With the lock held the sentinel can never be sent: the stop gives up after its timeout and the process exits
    (before the fix this hung at exit forever, as nornir 1.7.68 did on RC3-v2 sections 414 and 1516)."""
    result = _run(hold=True)
    assert result.returncode == 0
    assert "stopped" in result.stdout
    assert "abandoning the log queue" in result.stderr
