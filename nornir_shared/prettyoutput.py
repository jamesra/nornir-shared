import inspect
import logging
import os
import sys
import threading
import time
import typing
from typing import Any
import atexit
import json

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

ECLIPSE = 'ECLIPSE' in os.environ
CURSES = False
LogStartY = 16  # Status panel ends above this row; log pad is drawn from here down.

try:
    import curses as _curses_module
except ImportError:
    _curses_module = None  # type: ignore[assignment]

ProgressStartTime = None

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

def _stream_is_tty(stream) -> bool:
    """Return whether *stream* is a TTY; False when missing or not a TTY."""
    if stream is None:
        return False
    try:
        return stream.isatty()
    except (AttributeError, OSError, ValueError):
        return False


if not ECLIPSE:
    try:
        # Jan 30 2024
        # Curses is causing trouble on Linux installs, so removing it for now
        streams_tty_ok = (
            _stream_is_tty(sys.stdin)
            and _stream_is_tty(sys.stdout)
            and _stream_is_tty(sys.stderr)
        )
        if streams_tty_ok and _curses_module is not None:
            import curses
            CURSES = True
        else:
            CURSES = False
        pass
    except ImportError:
        CURSES = False
        pass

LastReportedProgress = 100

__IndentLevel = 0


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


def publish_early_run_meta(*, pipeline: str, volumepath: str,
                           status: str = "running", **fields) -> None:
    """Publish retained run metadata so the dashboard can list the build immediately.

    Delegates to :func:`nornir_shared.mqtt_telemetry.publish_early_run_meta` so
    host, pid, session, start time, and compute are filled automatically.
    """
    from nornir_shared import mqtt_telemetry
    mqtt_telemetry.publish_early_run_meta(
        pipeline=pipeline, volumepath=volumepath, status=status, **fields)


def publish_run_meta(*, status: str | None = None, retain: bool = True, **fields) -> None:
    """Thin wrapper for :func:`nornir_shared.mqtt_telemetry.publish_run_meta`."""
    from nornir_shared import mqtt_telemetry
    mqtt_telemetry.publish_run_meta(status=status, retain=retain, **fields)


def publish_run_event(event: str, **fields) -> None:
    """Thin wrapper for :func:`nornir_shared.mqtt_telemetry.publish_run_event`."""
    from nornir_shared import mqtt_telemetry
    mqtt_telemetry.publish_run_event(event, **fields)


def IncreaseIndent():
    global __IndentLevel
    __IndentLevel += 1


def DecreaseIndent():
    global __IndentLevel
    __IndentLevel -= 1


def ResetIndent():
    global __IndentLevel
    __IndentLevel = 0


stdscr = None

if CURSES:
    import atexit


    def __EndCurses__():
        curses.endwin()


    statusWindow = []
    logWindow = []

    cursesCoords = {"Cores": 1,
                    "Section": 2,
                    "Stage": 3,
                    "Task": 4,
                    "Progress": 5,
                    "PIDs": 6,
                    "Lock": 7,
                    "Path": 8,
                    "Cmd": 9
                    }  # type: dict[str, int]

    # sys.stdout = logFile

    try:
        stdscr = curses.initscr()
        (maxY, maxX) = stdscr.getmaxyx()
        if maxX == 0 or maxY == 0:
            raise RuntimeError(f"Terminal reported zero dimensions ({maxY}x{maxX}); curses unavailable")
        LogStartY = 16
        # Status occupies rows 0..14; log pad is drawn from LogStartY downward.
        # prefresh() returns ERR when smaxrow < sminrow (terminal shorter than layout).
        if maxY <= LogStartY:
            raise RuntimeError(
                f"Terminal too short for curses layout ({maxY} rows; need > {LogStartY})")
        ScreenWidth = maxX

        statusWindow = curses.newwin(15, maxX, 0, 0)
        logWindow = curses.newpad(9999, ScreenWidth)

        stdscr.erase()
        stdscr.refresh()

        logWindow.move(0, 0)
        logWindow.standout()
        statusWindow.standend()

        atexit.register(__EndCurses__)
    except BaseException as e:
        try:
            curses.endwin()
        except Exception:
            pass
        CURSES = False
        logging.getLogger(__name__).debug("Curses initialization failed, falling back to plain output: %s", e)


def _curses_error_type() -> type[BaseException]:
    """Return ``curses.error`` when available, else ``Exception``."""
    if _curses_module is not None:
        return _curses_module.error
    return Exception


def _disable_curses(reason: BaseException | str | None = None) -> None:
    """Turn off curses UI after a runtime failure (e.g. prefresh ERR on resize)."""
    global CURSES, stdscr, statusWindow, logWindow
    if not CURSES:
        return
    CURSES = False
    try:
        if _curses_module is not None:
            _curses_module.endwin()
    except Exception:
        pass
    stdscr = None
    statusWindow = []
    logWindow = []
    if reason is not None:
        logging.getLogger(__name__).debug("Curses disabled, falling back to plain output: %s", reason)


def _safe_status_refresh() -> None:
    """Refresh the status window; disable curses on terminal geometry errors."""
    if not CURSES:
        return
    try:
        statusWindow.refresh()  # type: ignore[union-attr]
    except _curses_error_type() as e:
        _disable_curses(e)


def _safe_log_pad_refresh(y_max: int, x_max: int) -> bool:
    """Refresh the log pad into the lower screen; return False if curses is unusable."""
    if not CURSES:
        return False
    # Pad refresh rectangle must be non-empty and on-screen.
    # smaxcol / smaxrow are inclusive; getmaxyx returns height/width, so subtract 1.
    if y_max <= LogStartY or x_max <= 0:
        _disable_curses(f"invalid log refresh region y={y_max} x={x_max} LogStartY={LogStartY}")
        return False
    try:
        logWindow.refresh(0, 0, LogStartY, 0, y_max - 1, x_max - 1)  # type: ignore[union-attr]
        return True
    except _curses_error_type() as e:
        _disable_curses(e)
        return False


def CurseString(topic: str, text: str, *, publish_status: bool = True):
    """Update the curses Stage line and optionally mirror it to MQTT status.

    ``publish_status=False`` keeps local TTY/console output without flooding the
    dashboard status topic (used for nested iterate stages that skip quickly).
    """
    output_message = topic + ": " + text
    if publish_status:
        _publish_mqtt_message('status', output_message, {'topic': topic})

    if CURSES:
        y = 0
        x = 0

        if topic in cursesCoords:
            y = cursesCoords[topic]

        try:
            (yMax, xMax) = statusWindow.getmaxyx()  # type: ignore[union-attr]

            outStr = topic + " : " + text
            # Log(outStr)
            statusWindow.addstr(y, x, outStr)  # type: ignore[union-attr]
            statusWindow.clrtoeol()  # type: ignore[union-attr]
            statusWindow.move(yMax - 1, 0)  # type: ignore[union-attr]
            _safe_status_refresh()
        except _curses_error_type() as e:
            _disable_curses(e)
            print(output_message)
    else:
        print(output_message)


def publish_task_progress(task_key: str, current: int, total: int,
                          name: str | None = None,
                          element: str | None = None,
                          path: str | None = None,
                          section: int | str | None = None) -> None:
    """Publish a nested ``iterate_progress`` track for long tile/file tasks.

    Used by :class:`TaskProgressReporter` (e.g. ``ConvertImagesInDict``).
    Lazy-imports telemetry to avoid import cycles.
    """
    if total <= 0:
        return
    from nornir_shared.mqtt_telemetry import publish_run_event

    fields: dict = {
        "current": int(current),
        "total": int(total),
        "depth": 1,
        "track_id": str(task_key),
        "label": name or str(task_key),
    }
    if element is not None:
        fields["element"] = element
    if path is not None:
        fields["path"] = path
    if section is not None:
        fields["section"] = section
    publish_run_event("iterate_progress", **fields)


def publish_task_complete(task_key: str, total: int) -> None:
    """Publish ``iterate_progress_complete`` so the dashboard removes the track."""
    from nornir_shared.mqtt_telemetry import publish_run_event

    publish_run_event(
        "iterate_progress_complete",
        track_id=str(task_key),
        total=int(total),
    )


class ThrottledProgressReporter:
    """Throttle shared by determinate dashboard progress tracks.

    Publishes 0/N on ``start``, then an ``update`` only when it reaches the
    total, moves at least ``max(1, total // 100)`` items, or ``min_interval_s``
    has passed since the last publish. Reporters with ``total <= 0`` publish
    nothing. ``complete`` on a never-started reporter is a no-op. Subclasses
    implement :meth:`_emit` and :meth:`_emit_complete`.
    """

    _track_id: str
    _total: int
    _min_interval_s: float
    _step: int
    _last_published: int
    _last_time: float
    _started: bool
    _completed: bool
    _section: int | str | None

    def __init__(self, track_id: str, total: int, *, min_interval_s: float = 0.25,
                 section: int | str | None = None) -> None:
        self._track_id = track_id
        self._total = max(0, int(total))
        self._min_interval_s = min_interval_s
        self._step = max(1, self._total // 100) if self._total else 1
        self._last_published = -1
        self._last_time = 0.0
        self._started = False
        self._completed = False
        self._section = section

    def start(self) -> None:
        """Publish the initial 0/N progress event."""
        if self._total <= 0 or self._started:
            return
        self._started = True
        self._publish(0)

    def update(self, current: int, **fields: Any) -> None:
        """Publish progress when enough items or time have elapsed.

        ``fields`` reach :meth:`_emit` only when this update is published.
        """
        if self._total <= 0 or self._completed:
            return
        if not self._started:
            self.start()
        current = min(max(0, int(current)), self._total)
        now = time.time()
        if (current >= self._total
                or self._last_published < 0
                or current - self._last_published >= self._step
                or now - self._last_time >= self._min_interval_s):
            self._publish(current, **fields)

    def complete(self) -> None:
        """Publish final progress then remove the track."""
        if self._completed or self._total <= 0 or not self._started:
            return
        self._completed = True
        self._publish(self._total)
        self._emit_complete()

    def _publish(self, current: int, **fields: Any) -> None:
        self._last_published = current
        self._last_time = time.time()
        self._emit(current, **fields)

    def _emit(self, current: int, **fields: Any) -> None:
        """Send one progress event for *current* items."""
        raise NotImplementedError

    def _emit_complete(self) -> None:
        """Send the event that removes the track."""
        raise NotImplementedError


class TaskProgressReporter(ThrottledProgressReporter):
    """Throttled secondary dashboard bar via ``publish_task_progress``."""

    _name: str | None
    _last_element: str | None
    _last_path: str | None

    def __init__(self, task_key: str, total: int, *, name: str | None = None,
                 min_interval_s: float = 0.25,
                 section: int | str | None = None) -> None:
        super().__init__(task_key, total, min_interval_s=min_interval_s, section=section)
        self._name = name
        self._last_element = None
        self._last_path = None

    def update(self, current: int, *, element: str | None = None,
               path: str | None = None) -> None:
        """Publish progress when due; *element* and *path* stick to later events."""
        # Start first so the initial 0/N event carries the previous element/path.
        self.start()
        if element is not None:
            self._last_element = element
        if path is not None:
            self._last_path = path
        super().update(current)

    def _emit(self, current: int, **fields: Any) -> None:
        publish_task_progress(
            self._track_id, current, self._total, name=self._name,
            element=self._last_element, path=self._last_path,
            section=self._section)

    def _emit_complete(self) -> None:
        publish_task_complete(self._track_id, self._total)


def CurseProgress(text: str, Progress: float, Total: float | None = None):
    """If Total is specified we display a percentage, otherwise
       a number"""

    # This is used to calculate an ETA for completion
    global LastReportedProgress
    global ProgressStartTime
    if Progress < LastReportedProgress:
        ProgressStartTime = float(time.time())

    console_width = 80

    LastReportedProgress = Progress
    # if Total is None:
    # 	Total = Progress
    # 	if(Total == 0):
    # 		Total = 1

    ProgressY = 0
    ProgressX = 0

    TaskX = 0
    TaskY = 0

    # Estimate how long until we reach total
    # ETASec = 0
    tstruct = None
    ETAString = ""
    fraction = None

    if Total is not None:
        fraction = float(Progress / float(Total))
        if fraction > 0:
            elapsedSec = float(time.time() - ProgressStartTime)  # type: ignore[operator]
            ETASec = (elapsedSec / fraction) * (1.0 - fraction)
            tstruct = time.gmtime(ETASec)
            ETAString = "ETA: " + time.strftime("%H:%M:%S", tstruct)

    # Prepare progress message for MQTT
    progress_info = {
        'progress': Progress,
        'total': Total,
        'fraction': fraction,
        'eta_string': ETAString,
        'label': text,
    }

    progress_message = text if text is not None else ""
    if fraction is not None:
        progress_message += f" {fraction:0.3g}"
        if ETAString:
            progress_message += " " + ETAString

    # Publish progress to MQTT
    _publish_mqtt_message('progress', progress_message, progress_info)

    if CURSES:
        try:
            (yMax, xMax) = statusWindow.getmaxyx()  # type: ignore[union-attr]

            if "Task" in cursesCoords:
                TaskY = cursesCoords["Task"]

            if "Progress" in cursesCoords:
                ProgressY = cursesCoords["Progress"]

            if text is not None:
                # TaskStr = "Task: " + text
                # Log(TaskStr)
                statusWindow.addnstr(TaskY, TaskX, "Task: " + text, console_width)  # type: ignore[union-attr]
                statusWindow.clrtoeol()  # type: ignore[union-attr]

            if Total is not None:
                progress_str = "Progress : %4.2f%%" % (fraction * 100.0)  # type: ignore[operator]
                if tstruct is not None:
                    progress_str = progress_str + "        " + ETAString

                # Log(ProgressStr)

                statusWindow.addnstr(ProgressY, ProgressX, progress_str, console_width)  # type: ignore[union-attr]
                statusWindow.clrtoeol()  # type: ignore[union-attr]
                statusWindow.move(yMax - 1, 0)  # type: ignore[union-attr]
                _safe_status_refresh()
        except _curses_error_type() as e:
            _disable_curses(e)
    else:
        output_str = text
        if output_str is None:
            output_str = ""

        if fraction is not None:
            output_str = f'{output_str} {fraction:0.3g}'
            if ETAString is not None:
                output_str += ETAString

        if ECLIPSE:
            print(output_str)
        else:
            # Erase previous output
            padding_needed = console_width - len(output_str)
            if padding_needed < 0:
                padding_needed = 0

            text = ('\b' * console_width) + output_str + (' ' * padding_needed)
            print(text)


def get_calling_func_name() -> str | None:
    """Beware that calling this function is fairly slow."""
    stack = inspect.stack()
    if len(stack) < 3:
        return None

    records = stack[2]
    if records is None:
        return None

    if len(records) < 4:
        return None

    func_name = records[3]

    module = inspect.getmodule(records[0])
    if module is None:
        return func_name

    mod_name = module.__name__

    return mod_name + "." + func_name


#   stack = traceback.extract_stack()
#   filename, codeline, funcName, text = stack[-3]

#   return funcName

def input_to_string(input_str: Any, tablevel: int = 0) -> str | None:
    """
    Converts an input variable into a string we can print in the log
    :param input_str:
    :param tablevel:
    :return:
    """
    if input_str is None:
        return None

    tabs = '\t' * tablevel

    if isinstance(input_str, str):
        return tabs + input_str

    if isinstance(input_str, (int, float)):
        return tabs + str(input_str)

    if isinstance(input_str, typing.Iterable):
        return os.linesep.join([tabs + input_to_string(obj, tablevel=tablevel + 1) for obj in input_str])  # type: ignore[operator]
    else:
        return tabs + str(input_str)


def Log(text: str | list[Any] | Any | None = None, logger_name: str | None = None):
    output = input_to_string(text)
    if output is None:
        return

    tabs = '  ' * __IndentLevel

    # output = tabs + output
    output.replace('\n', '\n' + tabs)

    # if logger_name is None:
    # logger_name = get_calling_func_name()

    logger = logging.getLogger(logger_name)
    logger.info(output, extra={'mqtt_published': True})

    # Publish to MQTT
    _publish_mqtt_message('info', output, {'logger_name': logger_name})

    if CURSES:
        output += os.linesep

        sys.stdout.write(output)
        sys.stdout.flush()

        try:
            numChars = len(output)

            (yMax, xMax) = stdscr.getmaxyx()  # type: ignore[union-attr]

            numLines = int(numChars / xMax) if xMax > 0 else 1
            if xMax > 0 and numChars % xMax != 0:
                numLines += 1

            logWindow.move(0, 0)  # type: ignore[union-attr]

            for i in range(numLines):
                logWindow.insertln()  # type: ignore[union-attr]

            logWindow.addstr(0, 0, output)  # type: ignore[union-attr]
            logWindow.clrtoeol()  # type: ignore[union-attr]
            if not _safe_log_pad_refresh(yMax, xMax):
                print(output)
        except _curses_error_type() as e:
            _disable_curses(e)
            print(output)
    elif ECLIPSE:
        output = output.replace('\b', '')
        print(output)
    else:
        print(output)


def error(error_message: str | None = None):
    LogErr(error_message, calling_func_name=get_calling_func_name())


def LogErr(error_message: str | None = None, calling_func_name: str | None = None):
    error_output = input_to_string(error_message)
    assert error_output is not None

    if error_output[-1] != '\n':
        error_output += '\n'

    if calling_func_name is None:
        calling_func_name = get_calling_func_name()

    # Emit exactly once locally and once to MQTT. The record is marked
    # mqtt_published so MQTTLogHandler (installed by SetupLogging) does not
    # publish it a second time. With no handlers configured, logging's
    # lastResort handler still writes it to stderr.
    logger = logging.getLogger(calling_func_name)
    logger.error(error_output, extra={'mqtt_published': True})

    _publish_mqtt_message('error', error_output, {'logger_name': calling_func_name})


def PrettyOutputModulePath() -> str:
    try:
        path = os.path.dirname(__file__)
    except:
        path = os.getcwd()

    return os.path.join(path, 'prettyoutput.py')

