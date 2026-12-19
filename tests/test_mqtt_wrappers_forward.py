"""prettyoutput's run-telemetry wrappers forward to mqtt_telemetry, and run meta takes its run id from the transport.

``prettyoutput.publish_run_meta`` / ``publish_early_run_meta`` are the names ``nornir-build`` calls; they must pass every
argument through unchanged. ``mqtt_telemetry.publish_run_meta`` creates a run id when the MQTT transport is available.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from hypothesis import given
from hypothesis import strategies as st
from nornir_shared import mqtt_telemetry, mqtt_transport, prettyoutput

_status = st.one_of(st.none(), st.sampled_from(["running", "completed", "failed"]))
_text = st.text(min_size=1, max_size=20)


class TestPrettyOutputTelemetryWrappers(unittest.TestCase):
    """The prettyoutput wrappers are pure pass-throughs."""

    @given(status=_status, retain=st.booleans(), pipeline=_text)
    def test_publish_run_meta_forwards_every_argument(self, status: str | None, retain: bool, pipeline: str) -> None:
        with mock.patch.object(mqtt_telemetry, "publish_run_meta") as target:
            prettyoutput.publish_run_meta(status=status, retain=retain, pipeline=pipeline)
        target.assert_called_once_with(status=status, retain=retain, pipeline=pipeline)

    @given(status=st.sampled_from(["running", "queued", "completed"]), pipeline=_text, volumepath=_text)
    def test_publish_early_run_meta_forwards_every_argument(self, status: str, pipeline: str, volumepath: str) -> None:
        with mock.patch.object(mqtt_telemetry, "publish_early_run_meta") as target:
            prettyoutput.publish_early_run_meta(pipeline=pipeline, volumepath=volumepath, status=status, host="h")
        target.assert_called_once_with(pipeline=pipeline, volumepath=volumepath, status=status, host="h")

    def test_publish_early_run_meta_defaults_to_running(self) -> None:
        with mock.patch.object(mqtt_telemetry, "publish_early_run_meta") as target:
            prettyoutput.publish_early_run_meta(pipeline="Prune", volumepath="/v")
        target.assert_called_once_with(pipeline="Prune", volumepath="/v", status="running")

    @given(event=_text, stage=_text)
    def test_publish_run_event_forwards_every_argument(self, event: str, stage: str) -> None:
        with mock.patch.object(mqtt_telemetry, "publish_run_event") as target:
            prettyoutput.publish_run_event(event, stage=stage, section=7)
        target.assert_called_once_with(event, stage=stage, section=7)

    def test_log_streaming_uses_the_transport_publisher(self) -> None:
        self.assertIs(prettyoutput._publish_mqtt_message, mqtt_transport._publish_mqtt_message)


class TestRunMetaRetain(unittest.TestCase):
    """mqtt_telemetry.publish_run_meta hands its retain flag to the transport unchanged."""

    def test_retain_false_reaches_the_transport(self) -> None:
        mqtt_telemetry.clear_retained_identity_cache()
        try:
            with mock.patch.dict(os.environ, {"NORNIR_RUN_ID": "env-run"}), \
                    mock.patch.object(mqtt_transport, "MQTT_AVAILABLE", False), \
                    mock.patch.object(mqtt_transport, "_publish_mqtt_message") as publish:
                mqtt_telemetry.publish_run_meta(status="running", retain=False)
        finally:
            mqtt_telemetry.clear_retained_identity_cache()
        self.assertIs(publish.call_args.kwargs["retain"], False)


class TestRunMetaRunId(unittest.TestCase):
    """With the transport available, run meta carries a created run id even when NORNIR_RUN_ID is unset."""

    def test_run_id_is_created_when_transport_is_available(self) -> None:
        env = {key: value for key, value in os.environ.items() if key != "NORNIR_RUN_ID"}
        mqtt_telemetry.clear_retained_identity_cache()
        try:
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(mqtt_transport, "MQTT_AVAILABLE", True), \
                    mock.patch.object(mqtt_transport, "_publish_mqtt_message") as publish:
                mqtt_telemetry.publish_run_meta(status="running", retain=False)
                created = os.environ.get("NORNIR_RUN_ID")
        finally:
            mqtt_telemetry.clear_retained_identity_cache()
        metadata = publish.call_args[0][2]
        self.assertTrue(metadata["run_id"])
        self.assertEqual(metadata["run_id"], created)

    def test_run_id_comes_from_the_environment_when_transport_is_missing(self) -> None:
        mqtt_telemetry.clear_retained_identity_cache()
        try:
            with mock.patch.dict(os.environ, {"NORNIR_RUN_ID": "env-run"}), \
                    mock.patch.object(mqtt_transport, "MQTT_AVAILABLE", False), \
                    mock.patch.object(mqtt_transport, "_publish_mqtt_message") as publish:
                mqtt_telemetry.publish_run_meta(status="running", retain=False)
        finally:
            mqtt_telemetry.clear_retained_identity_cache()
        self.assertEqual(publish.call_args[0][2]["run_id"], "env-run")


if __name__ == "__main__":
    unittest.main()
