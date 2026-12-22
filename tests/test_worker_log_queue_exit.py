"""A worker process exits promptly even when its log records cannot be sent, and still delivers them when they can."""
import subprocess
import sys
import textwrap

import pytest

_HOLDS_WLOCK = pytest.mark.skipif(sys.platform == "win32", reason="CPython sets multiprocessing.Queue._wlock to None on Windows (pipe writes are atomic there), so the test cannot hold the write lock")

SCRIPT = textwrap.dedent("""
    import logging, multiprocessing, time

    def child(q):
        from nornir_shared import misc
        misc.LOGGING_WORKER_FLUSH_TIMEOUT_S = 1.0
        misc.ConfigureWorkerQueueLogging(q, logging.INFO)
        logging.getLogger("w").info("hello from the worker")

    if __name__ == "__main__":
        ctx = multiprocessing.get_context("spawn")
        q = ctx.Queue(-1)
        if {hold}:
            q._wlock.acquire()  # what a sibling killed mid-write leaves behind
        p = ctx.Process(target=child, args=(q,))
        p.start()
        p.join(30)
        exited = not p.is_alive()
        if not exited:
            p.kill()
        record = None
        if not {hold}:
            try:
                record = q.get(timeout=5)
            except Exception:
                record = None
        print("exited" if exited else "alive", "record" if record is not None else "norecord", flush=True)
""")


def _run(hold: bool, tmp_path) -> str:
    """Run the scenario as a script file (a spawned worker re-imports ``__main__``, which ``-c`` cannot offer)."""
    script = tmp_path / "worker_scenario.py"
    script.write_text(SCRIPT.format(hold=hold), encoding="utf-8")
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@_HOLDS_WLOCK
def test_a_worker_whose_log_queue_is_blocked_still_exits(tmp_path) -> None:
    """The queue's write lock is held, so the feeder thread can never flush: the worker gives up after its timeout."""
    assert _run(hold=True, tmp_path=tmp_path) == "exited norecord"


def test_a_worker_delivers_its_records_when_the_queue_works(tmp_path) -> None:
    """Nothing blocks the queue: the record reaches the parent and the worker has exited."""
    assert _run(hold=False, tmp_path=tmp_path) == "exited record"
