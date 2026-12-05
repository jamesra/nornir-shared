"""Every handler nornir_shared.misc configures uses the one Nornir log format.

The format appears in log files read by people and tools, so each place that
builds a handler (MQTT forwarding, the multiprocess listener's handlers, and
both ``SetupLogging`` branches) must produce exactly the same line layout.
Each scenario runs in a fresh interpreter so the root logger and the
``logging_setup`` flag start clean.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

from nornir_shared import misc

EXPECTED_FORMAT = '%(levelname)s - %(name)s - %(message)s'

_SCENARIO_SCRIPT = textwrap.dedent(
    """
    import json, logging, os, sys
    from nornir_shared import misc

    scenario = sys.argv[1]
    os.environ.pop('ECLIPSE', None)
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)

    if scenario == 'mqtt':
        handlers = [misc._ensure_mqtt_log_handler()]
    elif scenario == 'standard':
        handlers = misc._build_standard_handlers(logging.INFO)
    elif scenario == 'setup_console':
        misc.SetupLogging()
        handlers = list(root.handlers)
    elif scenario == 'setup_file':
        misc.SetupLogging(LogToFile=True)
        handlers = list(root.handlers)
    else:
        raise ValueError(scenario)

    print(json.dumps([[type(h).__name__, h.formatter._fmt if h.formatter else None]
                      for h in handlers]))
    for handler in handlers:
        handler.close()
    """
)


def _run_scenario(scenario: str, log_root: str | None, test_output: str) -> list[list[str | None]]:
    """Run one handler-building scenario in a child process; return (type, format) per handler."""
    env = dict(os.environ)
    env.pop('ECLIPSE', None)
    env.pop('NORNIR_LOG_SESSION_ID', None)
    env['TESTOUTPUTPATH'] = test_output
    if log_root is None:
        env.pop('NORNIR_LOG_ROOT', None)
    else:
        env['NORNIR_LOG_ROOT'] = log_root
    completed = subprocess.run(
        [sys.executable, '-c', _SCENARIO_SCRIPT, scenario],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return json.loads(completed.stdout.strip().splitlines()[-1])


class TestEveryHandlerUsesTheNornirLogFormat(unittest.TestCase):
    """Pins the handler types and the format string of each logging setup path."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _assert_handlers(self, scenario: str, log_root: str | None,
                         expected_types: list[str]) -> None:
        handlers = _run_scenario(scenario, log_root, self._tmp.name)
        self.assertEqual([h[0] for h in handlers], expected_types)
        for handler_type, fmt in handlers:
            with self.subTest(handler=handler_type):
                self.assertEqual(fmt, EXPECTED_FORMAT)

    def test_module_constant_is_the_nornir_format(self) -> None:
        self.assertEqual(misc.LOG_FORMAT, EXPECTED_FORMAT)

    def test_mqtt_forwarding_handler(self) -> None:
        self._assert_handlers('mqtt', None, ['MQTTLogHandler'])

    def test_multiprocess_listener_handlers(self) -> None:
        log_root = os.path.join(self._tmp.name, 'logs')
        self._assert_handlers('standard', log_root,
                              ['FileHandler', 'FileHandler', 'StreamHandler'])

    def test_setup_logging_console_only(self) -> None:
        self._assert_handlers('setup_console', None,
                              ['StreamHandler', 'StreamHandler', 'MQTTLogHandler'])

    def test_setup_logging_to_file(self) -> None:
        self._assert_handlers('setup_file', None,
                              ['FileHandler', 'FileHandler', 'StreamHandler', 'MQTTLogHandler'])


if __name__ == '__main__':
    unittest.main()
