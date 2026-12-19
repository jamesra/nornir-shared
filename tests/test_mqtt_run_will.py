"""Tests for the run meta Last Will in nornir_shared.mqtt_transport.

A build killed without a clean disconnect (container recreate, SIGKILL) used to leave its retained
``nornir/run/<run_id>/meta`` at status "running" forever. The publishing client now carries a will that turns the
retained meta to "stale" with the run's other fields.
"""
import json
import os
import unittest
from typing import Any
from unittest import mock

from nornir_shared import mqtt_telemetry, mqtt_transport, prettyoutput

_RUN_ID = "unit-will-run"
_META_TOPIC = f"nornir/run/{_RUN_ID}/meta"


class TestRunMetaWill(unittest.TestCase):
    """The will follows the run's retained meta: set while running, cleared once the run has a final status."""

    _saved: dict[str, Any]
    _env: Any
    _patches: list[Any]

    def setUp(self) -> None:
        names = ("_mqtt_initialized", "_mqtt_client", "_mosquitto_process", "_run_meta", "_run_will",
                 "_connection_will")
        self._saved = {name: getattr(mqtt_transport, name) for name in names}
        mqtt_transport._mqtt_initialized = False
        mqtt_transport._mqtt_client = None
        mqtt_transport._mosquitto_process = None
        mqtt_transport._run_meta = None
        mqtt_transport._run_will = None
        mqtt_transport._connection_will = None
        mqtt_telemetry.clear_retained_identity_cache()
        self._env = mock.patch.dict(os.environ, {"NORNIR_RUN_ID": _RUN_ID}, clear=False)
        self._env.start()
        self._patches = [
            mock.patch("nornir_shared.mqtt_transport.MQTT_ENABLE", True),
            mock.patch("nornir_shared.mqtt_transport.MQTT_AVAILABLE", True),
            mock.patch("nornir_shared.mqtt_transport.MQTT_LEGACY_TOPICS", False),
            mock.patch("nornir_shared.mqtt_transport.start_mosquitto_broker", return_value=None),
            mock.patch("nornir_shared.mqtt_transport.atexit.register"),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self._patches):
            patch.stop()
        self._env.stop()
        for name, value in self._saved.items():
            setattr(mqtt_transport, name, value)
        mqtt_telemetry.clear_retained_identity_cache()

    def _new_client(self) -> mock.MagicMock:
        """Patch paho's Client class and return the mock instance _initialize_mqtt will create."""
        patch = mock.patch("nornir_shared.mqtt_transport.mqtt.Client")
        client_cls = patch.start()
        self._patches.append(patch)
        return client_cls.return_value

    @staticmethod
    def _will_payload(client: mock.MagicMock) -> dict:
        topic, body = client.will_set.call_args[0][:2]
        assert topic == _META_TOPIC
        return json.loads(body)

    def test_early_meta_sets_the_will_before_connecting(self) -> None:
        """The first meta of a build sets a retained will on its meta topic before connect_async."""
        client = self._new_client()
        client.is_connected.return_value = False

        prettyoutput.publish_early_run_meta(pipeline="AssembleTiles", volumepath="/storage1/RC1")

        names = [call[0] for call in client.method_calls]
        self.assertIn("will_set", names)
        self.assertLess(names.index("will_set"), names.index("connect_async"))
        self.assertTrue(client.will_set.call_args.kwargs.get("retain"))
        will = self._will_payload(client)
        self.assertEqual(will["status"], mqtt_transport.RUN_META_LOST_STATUS)
        self.assertEqual(will["status"], "stale")
        self.assertEqual(will["run_id"], _RUN_ID)
        self.assertEqual(will["pipeline"], "AssembleTiles")
        self.assertEqual(will["volumepath"], "/storage1/RC1")
        self.assertEqual(will["pid"], os.getpid())
        self.assertIn("host", will)
        self.assertIn("start_ts", will)
        # Without publish times the dashboard stamps the will with its arrival time.
        self.assertNotIn("ts", will)
        self.assertNotIn("timestamp", will)
        self.assertNotIn("end_ts", will)
        client.disconnect.assert_not_called()

    def test_log_only_process_has_no_will(self) -> None:
        """Pool workers publish logs but no meta: they must not get a will on the build's meta topic."""
        client = self._new_client()

        mqtt_transport._publish_mqtt_message("info", "worker log line")
        mqtt_transport._publish_mqtt_message("warning", "worker warning")

        client.will_set.assert_not_called()
        client.connect_async.assert_called_once()

    def test_meta_after_connect_reopens_the_connection_with_the_will(self) -> None:
        """A log published first connects without a will; the first running meta then reconnects with one."""
        client = self._new_client()
        mqtt_transport._publish_mqtt_message("warning", "before meta")
        client.will_set.assert_not_called()
        client.is_connected.return_value = True
        client.reset_mock()

        prettyoutput.publish_early_run_meta(pipeline="Prune", volumepath="/storage4/RC2")

        names = [call[0] for call in client.method_calls]
        # The meta goes out on the open connection, then a clean disconnect, then a connect with the will.
        self.assertEqual(names[0], "publish")
        self.assertLess(names.index("disconnect"), names.index("will_set"))
        self.assertLess(names.index("will_set"), names.index("connect_async"))
        self.assertLess(names.index("connect_async"), names.index("loop_start"))
        self.assertEqual(self._will_payload(client)["pipeline"], "Prune")

    def test_repeated_running_meta_does_not_reconnect(self) -> None:
        """Same fields again (only publish times differ): the will is unchanged, so no reconnect."""
        client = self._new_client()
        prettyoutput.publish_run_meta(status="running", pipeline="Prune", volumepath="/v")
        client.is_connected.return_value = True
        client.reset_mock()

        prettyoutput.publish_run_meta(status="running", pipeline="Prune", volumepath="/v")

        client.disconnect.assert_not_called()
        client.will_set.assert_not_called()

    def test_chain_segment_updates_the_will(self) -> None:
        """A --then segment's new pipeline name reaches the will."""
        client = self._new_client()
        prettyoutput.publish_run_meta(status="running", pipeline="Prune (1/2)", volumepath="/v")
        client.is_connected.return_value = True
        client.reset_mock()

        prettyoutput.publish_run_meta(status="running", pipeline="Mosaic (2/2)")

        client.disconnect.assert_called_once()
        will = self._will_payload(client)
        self.assertEqual(will["pipeline"], "Mosaic (2/2)")
        self.assertEqual(will["volumepath"], "/v")

    def test_final_status_clears_the_will_after_publishing(self) -> None:
        """completed/failed is published first, then the will is cleared so a late kill cannot overwrite it."""
        client = self._new_client()
        prettyoutput.publish_early_run_meta(pipeline="Prune", volumepath="/v")
        client.is_connected.return_value = True
        client.reset_mock()

        prettyoutput.publish_run_meta(status="completed", end_ts=123.0)

        names = [call[0] for call in client.method_calls]
        self.assertEqual(names[0], "publish")
        topic, body = client.publish.call_args_list[0][0][:2]
        self.assertEqual(topic, _META_TOPIC)
        self.assertEqual(json.loads(body)["status"], "completed")
        self.assertTrue(client.publish.call_args_list[0].kwargs.get("retain"))
        self.assertLess(names.index("disconnect"), names.index("will_clear"))
        self.assertLess(names.index("will_clear"), names.index("connect_async"))
        self.assertIsNone(mqtt_transport._run_will)

    def test_will_change_while_disconnected_does_not_force_a_reconnect(self) -> None:
        """While the network thread is still trying to connect, only the will is updated."""
        client = self._new_client()
        client.is_connected.return_value = False
        prettyoutput.publish_early_run_meta(pipeline="Prune", volumepath="/v")
        client.reset_mock()

        prettyoutput.publish_run_meta(status="failed")

        client.will_clear.assert_called_once()
        client.disconnect.assert_not_called()

    def test_on_connect_resends_the_last_retained_meta(self) -> None:
        """Meta published before the connection was up (dropped at QoS 0) is re-sent when it connects."""
        client = self._new_client()
        client.is_connected.return_value = False
        prettyoutput.publish_early_run_meta(pipeline="Prune", volumepath="/v")
        client.reset_mock()

        mqtt_transport._mqtt_client.on_connect(client, None, None, 0, None)

        client.publish.assert_called_once()
        topic, body = client.publish.call_args[0][:2]
        self.assertEqual(topic, _META_TOPIC)
        self.assertEqual(json.loads(body)["status"], "running")
        self.assertTrue(client.publish.call_args.kwargs.get("retain"))

    def test_on_connect_without_meta_publishes_nothing(self) -> None:
        client = self._new_client()
        mqtt_transport._publish_mqtt_message("info", "log only")
        client.reset_mock()

        mqtt_transport._mqtt_client.on_connect(client, None, None, 0, None)

        client.publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
