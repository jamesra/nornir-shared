"""With NORNIR_LOG_ROOT set, a process that logs to a folder (nornir-build's <volume>/logs) also fills the session log.

Only pool workers used to reach ``nornir-session-<id>.log``: the parent wrote just ``<volume>/logs/log-<id>.txt``,
so the session log lacked the main process's lines (Docs RC on 1.7.35).
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

_SCRIPT = textwrap.dedent(
    """
    import logging, sys
    from nornir_shared import misc
    misc.SetupLogging(OutputPath=sys.argv[1], Level=logging.DEBUG)
    logger = logging.getLogger('nornir_test.parent')
    logger.debug('parent-debug-line')
    logger.warning('parent-warning-line')
    logger.error('parent-error-line')
    # A worker's record, as ConfigureWorkerQueueLogging sends it.
    import logging.handlers
    worker = logging.getLogger('nornir_test.worker')
    worker.propagate = False
    worker.addHandler(logging.handlers.QueueHandler(misc._multiprocess_logging_queue))
    worker.error('worker-error-line')
    print('SESSION=' + misc.GetUnifiedSessionPaths()[1])
    print('ERRORS=' + misc.GetUnifiedSessionPaths()[2])
    print('SESSION_ID=' + misc._get_or_create_session_id())
    """
)


def test_parent_records_reach_session_and_volume_logs(tmp_path: Path) -> None:
    volume_logs = tmp_path / 'volume' / 'logs'
    env = dict(os.environ)
    env['NORNIR_LOG_ROOT'] = str(tmp_path / 'logroot')
    env.pop('NORNIR_LOG_SESSION_ID', None)
    env.pop('ECLIPSE', None)
    completed = subprocess.run([sys.executable, '-c', _SCRIPT, str(volume_logs)], capture_output=True, text=True,
                               env=env, check=False, timeout=120)
    assert completed.returncode == 0, completed.stderr
    paths = dict(line.split('=', 1) for line in completed.stdout.splitlines() if '=' in line)

    session_text = Path(paths['SESSION']).read_text(encoding='utf-8')
    session_errors_text = Path(paths['ERRORS']).read_text(encoding='utf-8')
    volume_text = (volume_logs / f"log-{paths['SESSION_ID']}.txt").read_text(encoding='utf-8')
    volume_errors_text = (volume_logs / f"log-{paths['SESSION_ID']}-Errors.txt").read_text(encoding='utf-8')

    for line in ('parent-debug-line', 'parent-warning-line', 'parent-error-line', 'Command line:'):
        assert line in session_text
        assert line in volume_text

    assert 'parent-warning-line' in session_errors_text
    assert 'parent-error-line' in session_errors_text
    assert 'parent-debug-line' not in session_errors_text

    # The volume errors file keeps its ERROR level.
    assert 'parent-error-line' in volume_errors_text
    assert 'parent-warning-line' not in volume_errors_text

    # The listener's console handler must not echo the parent's records a second time.
    assert completed.stderr.count('parent-error-line') == 1, completed.stderr

    # Workers' records still reach the console and the session files through the listener, as before.
    assert completed.stderr.count('worker-error-line') == 1, completed.stderr
    assert 'worker-error-line' in session_text
    assert 'worker-error-line' in session_errors_text
