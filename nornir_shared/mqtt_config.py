"""
MQTT configuration and mosquitto broker management for nornir_shared
"""
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Optional

# MQTT Configuration
# Clients must connect to a concrete address; never use 0.0.0.0.
MQTT_CONNECT_HOST = os.environ.get("NORNIR_MQTT_HOST", "127.0.0.1")
# Broker bind address (localhost-only by default).
MQTT_BIND_HOST = os.environ.get("NORNIR_MQTT_BIND", "127.0.0.1")
MQTT_PORT = int(os.environ.get("NORNIR_MQTT_PORT", "1883"))
# Seconds between MQTT keepalive pings; 60 is paho-mqtt's own default for connect(keepalive=).
MQTT_KEEPALIVE = 60

# Seconds to wait on a local mosquitto process (probe, terminate, stderr read).
# PROVISIONAL: no recorded source; settle by timing broker start and stop on the build hosts.
_MOSQUITTO_PROCESS_TIMEOUT_S = 5
# Seconds a newly started broker gets to bind its listener before the port is checked.
# PROVISIONAL: no recorded source; settle by timing mosquitto start to listening.
_MOSQUITTO_BIND_WAIT_S = 2

# Backward-compatible alias used by subscribers and CLI defaults.
MQTT_HOST = MQTT_CONNECT_HOST

# Run-scoped topic namespace (dashboard + console subscribers).
MQTT_RUN_TOPIC_ROOT = os.environ.get("NORNIR_MQTT_RUN_TOPIC_ROOT", "nornir/run").rstrip("/")

# When false, publishers skip MQTT entirely.
MQTT_ENABLE = os.environ.get("NORNIR_MQTT_ENABLE", "1").strip().lower() not in ("0", "false", "no")

# When true, also mirror messages to the legacy flat nornir/log/* topics.
MQTT_LEGACY_TOPICS = os.environ.get("NORNIR_MQTT_LEGACY_TOPICS", "0").strip().lower() in (
    "1", "true", "yes")

NORNIR_RUN_ID_ENV = "NORNIR_RUN_ID"
NORNIR_LOG_SESSION_ENV = "NORNIR_LOG_SESSION_ID"

# Legacy flat topics (back-compat; off by default for publishing).
MQTT_TOPICS = {
    'info': 'nornir/log/info',
    'error': 'nornir/log/error',
    'warning': 'nornir/log/warning',
    'debug': 'nornir/log/debug',
    'progress': 'nornir/log/progress',
    'status': 'nornir/log/status'
}

# Map severity/topic keys to run-scoped suffixes under MQTT_RUN_TOPIC_ROOT/{run_id}/.
_RUN_TOPIC_SUFFIXES = {
    'info': 'log/info',
    'warning': 'log/warning',
    'error': 'log/error',
    'debug': 'log/debug',
    'progress': 'progress',
    'status': 'status',
    'meta': 'meta',
    'event': 'event',
    'notes': 'notes',
}

# ``notes`` is retained plain UTF-8 text (not JSON) that whoever owns a job may write at any time, e.g.
# ``mosquitto_pub -r -t nornir/run/<RID>/notes -m "..."``; a new message notifies every subscriber. It holds only what
# the run's meta and other topics do not already say (pipeline, volume path, host, pid, times, status, compute are
# NOT repeated here): who owns the job and whether it is safe to kill, for example.
MAX_RUN_NOTES_BYTES = 4096


def is_local_mqtt_host(host: str | None = None) -> bool:
    """Return True when *host* is a loopback address suitable for embedded broker startup."""
    resolved = (MQTT_CONNECT_HOST if host is None else host).strip().lower()
    return resolved in ("127.0.0.1", "localhost", "::1")


def get_or_create_run_id() -> str:
    """Return the process run id, creating and exporting NORNIR_RUN_ID if needed.

    Derived from the unified logging session id plus a short random suffix so
    concurrent builds sharing a session stamp remain distinguishable.
    """
    existing = os.environ.get(NORNIR_RUN_ID_ENV)
    if existing is not None:
        stripped = existing.strip()
        if stripped:
            return stripped

    session = os.environ.get(NORNIR_LOG_SESSION_ENV)
    if session is not None:
        session = session.strip()
    if not session:
        session = time.strftime('%Y%m%d-%H%M%S', time.localtime())
        os.environ[NORNIR_LOG_SESSION_ENV] = session

    run_id = f"{session}-{secrets.token_hex(4)}"
    os.environ[NORNIR_RUN_ID_ENV] = run_id
    return run_id


def run_topic(suffix: str, run_id: str | None = None) -> str:
    """Build ``{MQTT_RUN_TOPIC_ROOT}/{run_id}/{suffix}`` for a run-scoped publish/subscribe."""
    rid = get_or_create_run_id() if run_id is None else run_id
    clean_suffix = suffix.lstrip("/")
    return f"{MQTT_RUN_TOPIC_ROOT}/{rid}/{clean_suffix}"


def run_topic_for_key(topic_key: str, run_id: str | None = None) -> str:
    """Map a severity/topic key (info, progress, meta, …) to its run-scoped MQTT topic."""
    suffix = _RUN_TOPIC_SUFFIXES.get(topic_key, f"log/{topic_key}")
    return run_topic(suffix, run_id=run_id)


def parse_log_payload(raw: bytes) -> tuple[dict[str, Any], Any, Any, Any]:
    """Decode a prettyoutput log payload into ``(payload, message, severity, timestamp)``.

    Missing fields default to ``''``, ``'info'`` and the receive time. Values are
    returned as published, unchecked. Raises on bytes that are not UTF-8 JSON or
    JSON that is not an object; subscribers catch that and report it.
    """
    payload = json.loads(raw.decode())
    return (payload, payload.get('message', ''), payload.get('severity', 'info'),
            payload.get('timestamp', time.time()))


def is_port_in_use(host: str, port: int) -> bool:
    """Return True when the given host/port is already bound."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return False
        except OSError:
            return True


def create_mosquitto_config(bind_host: str | None = None, port: int | None = None) -> str:
    """Create a basic mosquitto configuration file for localhost-only access."""
    listener_host = MQTT_BIND_HOST if bind_host is None else bind_host
    listener_port = MQTT_PORT if port is None else port
    config_content = f"""
# Mosquitto configuration for nornir_shared
# Only accepts connections from {listener_host}, no authentication

listener {listener_port} {listener_host}

allow_anonymous true

# Log settings
log_dest stdout
log_type error
log_type warning
log_type notice
log_type information

# Disable persistence to avoid file system issues
persistence false

# Disable websockets
websockets_log_level 0
"""

    # Create temporary config file
    config_fd, config_path = tempfile.mkstemp(suffix='.conf', prefix='mosquitto_nornir_')
    try:
        with os.fdopen(config_fd, 'w') as f:
            f.write(config_content)
        return config_path
    except Exception:
        os.close(config_fd)
        raise


def _resolve_mosquitto_executable() -> str | None:
    """Return the mosquitto executable path when available on this platform."""
    which_path = shutil.which('mosquitto')
    if which_path:
        return which_path

    if not sys.platform.startswith('win'):
        return None

    possible_paths = [
        'C:/Program Files/mosquitto/mosquitto.exe',
        'C:/Program Files (x86)/mosquitto/mosquitto.exe',
    ]

    for path in possible_paths:
        try:
            subprocess.run([path, '--help'], capture_output=True, timeout=_MOSQUITTO_PROCESS_TIMEOUT_S, check=False)
            return path
        except (subprocess.TimeoutExpired, FileNotFoundError):
            continue

    return None


def start_mosquitto_broker() -> Optional[subprocess.Popen]:
    """
    Start mosquitto broker if it is not already running.

    Returns the subprocess.Popen object if this call started the broker, or None
    when a broker is already listening or startup failed.
    """
    logger = logging.getLogger(__name__)
    logger.debug(
        "start_mosquitto_broker bind=%s connect=%s port=%s platform=%s",
        MQTT_BIND_HOST,
        MQTT_CONNECT_HOST,
        MQTT_PORT,
        sys.platform,
    )

    if is_port_in_use(MQTT_BIND_HOST, MQTT_PORT):
        logger.info("MQTT broker already running on %s:%s", MQTT_BIND_HOST, MQTT_PORT)
        return None

    config_path: str | None = None
    process: subprocess.Popen | None = None

    try:
        config_path = create_mosquitto_config()
        mosquitto_path = _resolve_mosquitto_executable()
        if mosquitto_path is None:
            logger.warning("mosquitto executable not found. Please install mosquitto or ensure it is in PATH")
            return None

        process = subprocess.Popen(
            [mosquitto_path, '-c', config_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_CONSOLE if sys.platform.startswith('win') else 0,
        )

        # Give the broker a moment to bind the listener.
        time.sleep(_MOSQUITTO_BIND_WAIT_S)

        if process.poll() is None and is_port_in_use(MQTT_BIND_HOST, MQTT_PORT):
            logger.info("Successfully started mosquitto broker on %s:%s", MQTT_BIND_HOST, MQTT_PORT)
            # Keep config alive while the broker runs; stop_mosquitto_broker removes it.
            setattr(process, '_nornir_mosquitto_config', config_path)
            config_path = None
            return process

        # Stop it before reading stderr: a broker that is still running but not listening on the
        # expected address never closes stderr, and reading it first blocked forever (seen in a
        # dev container, where a pool submit's telemetry hung a test for over 240 s).
        stderr = ""
        try:
            process.terminate()
            try:
                _, err = process.communicate(timeout=_MOSQUITTO_PROCESS_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                _, err = process.communicate(timeout=_MOSQUITTO_PROCESS_TIMEOUT_S)
            if err:
                stderr = err.decode(errors="replace").strip()
        except Exception:
            pass
        logger.info("Failed to start mosquitto broker%s", f": {stderr}" if stderr else "")
        return None

    except FileNotFoundError:
        logger.warning("mosquitto executable not found. Please install mosquitto or ensure it is in PATH")
        return None
    except Exception as e:
        logger.error("Error starting mosquitto: %s", e)
        if process is not None:
            try:
                process.terminate()
            except Exception:
                pass
        return None
    finally:
        if config_path is not None:
            try:
                os.remove(config_path)
            except OSError:
                pass


def stop_mosquitto_broker(process: subprocess.Popen):
    """Stop the mosquitto broker process."""
    if process and process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=_MOSQUITTO_PROCESS_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    config_path = getattr(process, '_nornir_mosquitto_config', None) if process else None
    if config_path:
        try:
            os.remove(config_path)
        except OSError:
            pass
        try:
            delattr(process, '_nornir_mosquitto_config')
        except AttributeError:
            pass


def __main__():
    """Main function to test the mosquitto broker."""
    start_mosquitto_broker()
