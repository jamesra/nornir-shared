"""MQTT transport for nornir_shared: the paho client, the optional local broker, and the run's Last Will.

:mod:`nornir_shared.prettyoutput` (console and log streaming) and :mod:`nornir_shared.mqtt_telemetry` (run meta and
pipeline events) both publish through :func:`_publish_mqtt_message` and :func:`_publish_mqtt_text`. This module imports
neither of them, so the two stay free of an import cycle.
"""
import atexit
import json
import logging
import threading
import time
from typing import Any

# MQTT imports and setup
try:
    import paho.mqtt.client as mqtt
    import paho.mqtt.enums as mqtt_enum
    from paho.mqtt.properties import Properties
    from paho.mqtt.reasoncodes import ReasonCode

    from nornir_shared.mqtt_config import (
        MQTT_CONNECT_HOST,
        MQTT_ENABLE,
        MQTT_KEEPALIVE,
        MQTT_LEGACY_TOPICS,
        MQTT_PORT,
        MQTT_TOPICS,
        get_or_create_run_id,
        is_local_mqtt_host,
        run_topic_for_key,
        start_mosquitto_broker,
        stop_mosquitto_broker,
    )

    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False
    MQTT_ENABLE = False
    MQTT_LEGACY_TOPICS = False

# MQTT client globals
_mqtt_client = None
_mosquitto_process = None
_mqtt_initialized = False

# Retained run meta and its Last Will. Only the process that publishes run meta (the build, not its pool workers) has
# them. The broker publishes the will when the connection drops without a clean disconnect (a killed process), so a
# killed build's retained meta turns from "running" to "stale" instead of staying "running" forever.
RUN_META_LOST_STATUS = "stale"
_run_meta: tuple[str, str] | None = None  # (topic, body) of the last retained meta; re-sent on every connect
_run_will: tuple[str, str] | None = None  # (topic, body) the will should be; None while the run is not running
_connection_will: tuple[str, str] | None = None  # the will the current connection was opened with
_run_will_lock = threading.Lock()


def _initialize_mqtt():
    """Initialize MQTT client and start mosquitto broker if needed."""
    global _mqtt_client, _mosquitto_process, _mqtt_initialized

    if not MQTT_AVAILABLE or not MQTT_ENABLE or _mqtt_initialized:
        return

    # Mark initialized before attempting startup so worker log calls do not retry
    # broker startup on every message when mosquitto is unavailable or misconfigured.
    _mqtt_initialized = True

    try:
        # Only auto-start an embedded broker for loopback; remote hosts are external.
        if is_local_mqtt_host(MQTT_CONNECT_HOST):
            _mosquitto_process = start_mosquitto_broker()
        else:
            _mosquitto_process = None

        _mqtt_client = mqtt.Client(callback_api_version=mqtt_enum.CallbackAPIVersion.VERSION2)

        def on_connect(client: mqtt.Client,
                       userdata: Any,
                       connect_flags: mqtt.ConnectFlags,
                       reason_code: ReasonCode,
                       properties: Properties | None = None):
            if reason_code == 0:  # SUCCESS:
                logging.getLogger(__name__).info("Connected to MQTT broker")
                # Publishes made before the connection was up are dropped (QoS 0), and a will may have replaced the
                # retained meta during an outage, so every connect re-sends the run's last retained meta.
                run_meta = _run_meta
                if run_meta is not None:
                    client.publish(run_meta[0], run_meta[1], retain=True)
            else:
                logging.getLogger(__name__).error(f"Failed to connect to MQTT broker: {reason_code}")

        def on_disconnect(client: mqtt.Client,
                          userdata: Any,
                          disconnect_flags: mqtt.DisconnectFlags,
                          reason_code: ReasonCode,
                          properties: Properties | None = None):
            logging.getLogger(__name__).info("Disconnected from MQTT broker")

        _mqtt_client.on_connect = on_connect
        _mqtt_client.on_disconnect = on_disconnect

        # connect_async: the network thread keeps retrying (1 s backing off to 60 s) until the broker answers, so a
        # build started before the dashboard reports once the dashboard is up; publishes before that are dropped.
        _mqtt_client.reconnect_delay_set(min_delay=1, max_delay=60)
        with _run_will_lock:
            _set_client_will(_mqtt_client, _run_will)
        _mqtt_client.connect_async(MQTT_CONNECT_HOST, MQTT_PORT, MQTT_KEEPALIVE)
        _mqtt_client.loop_start()

        atexit.register(_cleanup_mqtt)

    except Exception as e:
        logging.getLogger(__name__).info(f"Failed to initialize MQTT: {e}")
        _mqtt_client = None


def _cleanup_mqtt():
    """Cleanup MQTT client and broker"""
    global _mqtt_client, _mosquitto_process

    if _mqtt_client:
        try:
            _mqtt_client.loop_stop()
            _mqtt_client.disconnect()
        except:
            pass
        _mqtt_client = None

    if _mosquitto_process:
        try:
            stop_mosquitto_broker(_mosquitto_process)
        except:
            pass
        _mosquitto_process = None


def _set_client_will(client, will: tuple[str, str] | None) -> None:
    """Set (or clear) *client*'s Last Will to *will* and record it as the will of its next connection.

    The broker keeps the will a connection was opened with, so this takes effect at the next connect.
    """
    global _connection_will
    if will is None:
        client.will_clear()
    else:
        client.will_set(will[0], will[1], retain=True)
    _connection_will = will


def _record_run_meta(topic: str, payload: dict, body: str) -> None:
    """Remember the run's retained meta and work out the will that matches its status.

    A "running" meta gets a will with the same fields and status :data:`RUN_META_LOST_STATUS`, without the publish
    times (subscribers then stamp it with the time it arrives) or ``end_ts``. Any other status (completed, failed, ...)
    clears the will, so a process killed after it finished cannot overwrite its final status. Meta without a status
    leaves the will unchanged.
    """
    global _run_meta, _run_will
    _run_meta = (topic, body)
    status = payload.get('status')
    if status is None:
        return
    if status != 'running':
        _run_will = None
        return
    will_payload = {key: value for key, value in payload.items() if key not in ('timestamp', 'ts', 'end_ts')}
    will_payload['status'] = RUN_META_LOST_STATUS
    _run_will = (topic, json.dumps(will_payload, sort_keys=True))


def _sync_run_will() -> None:
    """Reopen the MQTT connection with the run's current will when the open one carries another.

    The disconnect is clean, so the broker drops the old will instead of publishing it, and it goes out after every
    publish already queued. The new connection re-sends the retained meta (``on_connect``). While not connected, the
    network thread's next connect attempt picks up the new will, so no reconnect is forced.
    """
    client = _mqtt_client
    if client is None:
        return
    with _run_will_lock:
        if _run_will == _connection_will:
            return
        if not client.is_connected():
            _set_client_will(client, _run_will)
            return
        client.disconnect()
        client.loop_stop()
        _set_client_will(client, _run_will)
        client.connect_async(MQTT_CONNECT_HOST, MQTT_PORT, MQTT_KEEPALIVE)
        client.loop_start()


def _publish_mqtt_message(topic_key: str, message: str, metadata: dict | None = None,
                          *, retain: bool = False):
    """Publish a message to the run-scoped MQTT topic (and legacy flat topics if enabled).

    A retained ``meta`` publish also keeps the connection's Last Will in step with the run's status
    (:func:`_record_run_meta`).
    """
    global _mqtt_client

    if not MQTT_AVAILABLE or not MQTT_ENABLE:
        return

    try:
        run_id = get_or_create_run_id()
        now = time.time()
        payload = {
            'run_id': run_id,
            'message': message,
            'timestamp': now,
            'ts': now,
            'severity': topic_key,
        }

        if metadata is not None:
            payload.update(metadata)

        topic = run_topic_for_key(topic_key, run_id=run_id)
        body = json.dumps(payload)
        run_meta = topic_key == 'meta' and retain
        if run_meta:
            # Before the first connect, so the client connects with the will already set.
            _record_run_meta(topic, payload, body)

        if not _mqtt_initialized:
            _initialize_mqtt()

        if not _mqtt_client:
            return

        _mqtt_client.publish(topic, body, retain=retain)

        if MQTT_LEGACY_TOPICS and topic_key in MQTT_TOPICS:
            _mqtt_client.publish(MQTT_TOPICS[topic_key], body, retain=False)

        if run_meta:
            _sync_run_will()

    except Exception as e:
        logging.getLogger(__name__).warning(f"Failed to publish MQTT message: {e}")


def _publish_mqtt_text(topic_key: str, text: str, *, retain: bool = False) -> None:
    """Publish *text* unchanged (not wrapped in JSON) to the run-scoped topic for *topic_key*."""
    if not MQTT_AVAILABLE or not MQTT_ENABLE:
        return
    if not _mqtt_initialized:
        _initialize_mqtt()
    if not _mqtt_client:
        return
    try:
        _mqtt_client.publish(run_topic_for_key(topic_key, run_id=get_or_create_run_id()), text.encode('utf-8'),
                             retain=retain)
    except Exception as e:
        logging.getLogger(__name__).warning(f"Failed to publish MQTT text: {e}")
