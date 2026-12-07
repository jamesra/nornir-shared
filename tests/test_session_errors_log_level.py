"""The session errors file holds WARNING and above only (docs/development/logging.rst).

The queue listener used to ignore its handlers' levels, so ``nornir-session-*-errors.log`` received every record
and was byte-identical to the full session log (Docs RC, 2026-12-06).
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_SCRIPT = textwrap.dedent(
    """
    import logging, logging.handlers, sys
    from nornir_shared import misc
    queue = misc.StartMultiprocessLoggingListener(level=logging.DEBUG)
    logger = logging.getLogger('nornir_test.session_levels')
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    logger.addHandler(logging.handlers.QueueHandler(queue))
    logger.debug('debug-line')
    logger.info('info-line')
    logger.warning('warning-line')
    logger.error('error-line')
    misc.StopMultiprocessLoggingListener()
    print('SESSION=' + misc.GetUnifiedSessionPaths()[1])
    print('ERRORS=' + misc.GetUnifiedSessionPaths()[2])
    """
)


def _run_in_fresh_process(log_root: Path, script: str) -> tuple[str, str]:
    """Run *script* (one record per level) in a new process; return (session text, errors text)."""
    env = dict(os.environ)
    env['NORNIR_LOG_ROOT'] = str(log_root)
    env.pop('NORNIR_LOG_SESSION_ID', None)
    env['ECLIPSE'] = '1'  # no console handler: keep the test output quiet
    completed = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, env=env,
                               check=False, timeout=120)
    assert completed.returncode == 0, completed.stderr
    paths = dict(line.split('=', 1) for line in completed.stdout.splitlines() if '=' in line)
    return Path(paths['SESSION']).read_text(encoding='utf-8'), Path(paths['ERRORS']).read_text(encoding='utf-8')


_SETUP_LOGGING_SCRIPT = textwrap.dedent(
    """
    import logging
    from nornir_shared import misc
    misc.SetupLogging(Level=logging.DEBUG)
    logger = logging.getLogger('nornir_test.session_levels')
    logger.debug('debug-line')
    logger.info('info-line')
    logger.warning('warning-line')
    logger.error('error-line')
    logging.shutdown()
    print('SESSION=' + misc.GetUnifiedSessionPaths()[1])
    print('ERRORS=' + misc.GetUnifiedSessionPaths()[2])
    """
)


@pytest.mark.parametrize('script', [_SCRIPT, _SETUP_LOGGING_SCRIPT], ids=['queue_listener', 'setup_logging'])
def test_errors_file_holds_warning_and_above_only(tmp_path: Path, script: str) -> None:
    session_text, errors_text = _run_in_fresh_process(tmp_path, script)

    for line in ('debug-line', 'info-line', 'warning-line', 'error-line'):
        assert line in session_text

    assert 'warning-line' in errors_text
    assert 'error-line' in errors_text
    assert 'debug-line' not in errors_text
    assert 'info-line' not in errors_text
