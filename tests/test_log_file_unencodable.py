"""Log files escape characters their encoding cannot hold instead of raising.

Log files use the locale encoding, cp1252 on Windows. The "→" in stage labels raised UnicodeEncodeError in the
multiprocess listener's session-file handlers, printed a traceback and lost the line (Docs RC, TEMAlign, 2026-12-07).
Each scenario runs in a fresh interpreter so the root logger and the ``logging_setup`` flag start clean.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap

import pytest

_SCENARIO_SCRIPT = textwrap.dedent(
    """
    import json, logging, os, sys
    from nornir_shared import misc

    scenario = sys.argv[1]
    os.environ.pop('ECLIPSE', None)
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)

    if scenario == 'standard':
        handlers = misc._build_standard_handlers(logging.INFO)
    elif scenario == 'setup_file':
        misc.SetupLogging(LogToFile=True)
        handlers = list(root.handlers)
    else:
        raise ValueError(scenario)

    files = []
    for handler in handlers:
        if isinstance(handler, logging.FileHandler):
            record = logging.LogRecord('root', logging.WARNING, 'scenario.py', 1, 'StosGridRefine \\u2192 Grid32', None,
                                       None)
            handler.handle(record)
            handler.flush()
            files.append([handler.baseFilename, handler.encoding])
    for handler in handlers:
        handler.close()
    print(json.dumps(files))
    """
)


@pytest.mark.parametrize('scenario', ['standard', 'setup_file'])
def test_unencodable_character_is_written_without_a_traceback(scenario: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        for name in ('ECLIPSE', 'NORNIR_LOG_SESSION_ID', 'PYTHONIOENCODING', 'PYTHONUTF8'):
            env.pop(name, None)
        env['TESTOUTPUTPATH'] = tmp
        env['NORNIR_LOG_ROOT'] = os.path.join(tmp, 'logs')
        completed = subprocess.run([sys.executable, '-c', _SCENARIO_SCRIPT, scenario], capture_output=True,
                                   text=True, encoding='utf-8', errors='replace', check=False, env=env)

        assert completed.returncode == 0, completed.stderr
        assert 'UnicodeEncodeError' not in completed.stderr
        files = json.loads(completed.stdout.strip().splitlines()[-1])
        assert files, 'the scenario built no file handler'
        for path, encoding in files:
            with open(path, encoding=encoding) as f:
                text = f.read()
            assert 'StosGridRefine → Grid32' in text or 'StosGridRefine \\u2192 Grid32' in text, path
