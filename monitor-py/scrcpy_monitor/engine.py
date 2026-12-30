import os
import queue
import re
import select
import socket
import subprocess
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from . import logic, windowing
from .logcat import LogcatCapture
from .logic import connection_type, safe_name
from .system import (IS_WINDOWS, BackgroundCommand, ScrcpyProcess, hidden_kwargs, kill_process, kill_tree,
                     list_processes, log, pid_alive, read_json, run_hidden, send_interrupt, stop_gracefully,
                     write_json)

POWER_WATCH_COMMAND = ('while [ -z $(getprop sys.shutdown.requested)$(getprop sys.powerctl) ]; do sleep 1; done; '
                       'echo $(getprop sys.shutdown.requested)/$(getprop sys.powerctl)')


def _seconds(delta):
    return delta.total_seconds()


class Session:
    def __init__(self, serial, port, control_path, software_encoder, record_pending):
        now = datetime.now()
        self.serial = serial
        self.port = port
        self.safe_serial = safe_name(serial)
        self.name = None
        self.title = serial
        self.connection = connection_type(serial)
        self.last_state = None
        self.booted_at = None
        self.next_ready_check = 0
        self.next_connect = now
        self.connector = None
        self.connector_started = 0.0
        self.drop_since = None
        self.user_closed = False
        self.disconnected = False
        self.missing_since = None
        self.gone_since = None
        self.power_watch = None
        self.next_power_watch = now
        self.restarting_at = None
        self.powering_off = False
        self.pending_action = None
        self.action = None
        self.moved_to = None
        self.move_address = None
        self.move_deadline = now
        self.display = None
        self.display_started_at = None
        self.window_shown = False
        self.natural_size = 0
        self.next_wake = now
        self.display_failures = 0
        self.next_display_attempt = now
        self.recording = False
        self.recording_started_at = None
        self.record_clock = logic.RecordClock()
        self.recording_base = None
        self.parts = []
        self.recorder = None
        self.recorder_started_at = None
        self.recorder_part = None
        self.recorder_log = None
        self.codec_error_at = None
        self.recorder_failures = 0
        self.next_record_attempt = now
        self.software_encoder = software_encoder
        self.encoder_search = None
        self.control_path = control_path
        self.stopping = False
        self.record_pending = record_pending
        self.combine_member = None
        self.part_starts = {}
        self.part_start_pending = False
        self.log_capture = None
        self.log_start = None

    @property
    def acting(self):
        return bool(self.pending_action or self.action and not self.action.done)

    @property
    def log_starting(self):
        return bool(self.log_start and not self.log_start.done)


class SessionView:
    __slots__ = ('serial', 'title', 'connection', 'status', 'recording_label', 'recording', 'user_closed',
                 'disconnected', 'standby', 'last_state', 'moved_to', 'stopping', 'window_shown', 'pid',
                 'logs_label', 'logging', 'log_path')

    def __init__(self, **values):
        for key, value in values.items():
            setattr(self, key, value)

    @staticmethod
    def _text(label):
        prefix, elapsed, suffix = label
        return prefix + (logic.format_elapsed(elapsed()) if elapsed else '') + suffix

    @property
    def recording_text(self):
        return self._text(self.recording_label)

    @property
    def logs_text(self):
        return self._text(self.logs_label)


class Snapshot:
    def __init__(self, sessions=(), **values):
        self.sessions = list(sessions)
        self.discovery_status = values.get('discovery_status', 'Wi-Fi scan: waiting')
        self.scan_enabled = values.get('scan_enabled', False)
        self.refresh_enabled = values.get('refresh_enabled', False)
        self.record_dir = values.get('record_dir', '')
        self.device_log_dir = values.get('device_log_dir', '')
        self.log_handovers = values.get('log_handovers', 0)
        self.merges = values.get('merges', 0)
        self.combines = values.get('combines', 0)
        self.labels = values.get('labels', 0)
        self.combine_active = values.get('combine_active', False)
        self.connecting = values.get('connecting', [])
        self.exiting = values.get('exiting', False)
        self.scan_ports = values.get('scan_ports', list(logic.DEFAULT_SCAN_PORTS))
        self.discovery_off = values.get('discovery_off', False)
        self.disk_free = values.get('disk_free', -1)
        self.disk_dir = values.get('disk_dir')
        self.version_warning = values.get('version_warning', '')


class Options:
    def __init__(self, **values):
        self.serials = []
        self.record = False
        self.record_dir = None
        self.device_log_dir = None
        self.log_apps = []
        self.record_encoder = 'auto'
        self.record_args = []
        self.keep_parts = False
        self.no_discovery = False
        self.scrcpy_args = []
        self.port_base = logic.PORT_BASE
        self.poll_seconds = 2
        self.__dict__.update(values)


class Tools:
    def __init__(self, scrcpy, adb, ffmpeg, ffprobe, env):
        self.scrcpy = scrcpy
        self.adb = adb
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.env = env


class Steps:
    def __init__(self, engine, commands):
        self.engine = engine
        self.commands = commands
        self.started = False
        self.job = None
        self.done = False

    def _next(self, output):
        self.job = None
        self.started = True
        try:
            return self.commands.send(output)
        except StopIteration:
            self.done = True
        except Exception:
            self.done = True
            raise

    def advance(self, output=None):
        if self.done:
            return
        command = self._next(output)
        if command is None:
            return
        if self.engine.adb_failed_since:
            self.engine.post(lambda: self.advance(''))
        else:
            self.job = self.engine.start_job([self.engine.tools.adb] + command, 5, self.advance)

    def finish(self):
        output = self.job.wait(5) if self.job else '' if self.started else None
        while not self.done:
            command = self._next(output)
            if command is not None:
                output = self.engine.adb(command, 5)

    def cancel(self):
        self.done = True


class Probe:
    def __init__(self, targets):
        self.targets = list(targets)
        self.open = []
        self.cancelled = False
        self.done = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            for start in range(0, len(self.targets), 400):
                if self.cancelled:
                    break
                self._batch(self.targets[start:start + 400])
        finally:
            self.done.set()

    def _batch(self, batch):
        pending = {}
        for address in batch:
            ip, port = address.rsplit(':', 1)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            try:
                sock.connect_ex((ip, int(port)))
                pending[sock] = address
            except OSError:
                sock.close()
        deadline = time.monotonic() + 1.5
        try:
            while pending and not self.cancelled:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sockets = list(pending)
                _, writable, failed = select.select([], sockets, sockets, min(remaining, 0.5))
                for sock in set(writable) | set(failed):
                    address = pending.pop(sock, None)
                    if address is None:
                        continue
                    if sock in writable and sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                        self.open.append(address)
                    sock.close()
        finally:
            for sock in pending:
                sock.close()

    def complete(self):
        return list(self.open) if self.done.is_set() else None

    def stop(self):
        self.cancelled = True


def local_networks():
    from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface
    skip = re.compile(r'virtualbox|vmware|vethernet|hyper-v|docker|^veth|^br-|wsl|tailscale|zerotier|^utun|^awdl|^llw',
                      re.I)
    networks = []
    for nic in QNetworkInterface.allInterfaces():
        flags = nic.flags()
        if not (flags & QNetworkInterface.InterfaceFlag.IsUp) or not (flags & QNetworkInterface.InterfaceFlag.IsRunning):
            continue
        if flags & QNetworkInterface.InterfaceFlag.IsLoopBack:
            continue
        if nic.type() in (QNetworkInterface.InterfaceType.Loopback, QNetworkInterface.InterfaceType.Virtual):
            continue
        if skip.search(nic.humanReadableName()) or skip.search(nic.name()):
            continue
        for entry in nic.addressEntries():
            address = entry.ip()
            if address.protocol() != QAbstractSocket.NetworkLayerProtocol.IPv4Protocol:
                continue
            text = address.toString()
            if text.startswith('169.254.') or text.startswith('127.'):
                continue
            networks.append((text, entry.prefixLength()))
    return networks


def new_combine_header(text, width, height, path):
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(40, 40, 40))
    font = QFont()
    font.setBold(True)
    size = max(8.0, height * 0.55)
    font.setPixelSize(int(size))
    while size > 8 and QFontMetricsF(font).horizontalAdvance(text) > width - 8:
        size = max(8.0, size - 1)
        font.setPixelSize(int(size))
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255))
        elided = QFontMetricsF(font).elidedText(text, Qt.TextElideMode.ElideRight, width - 8)
        painter.drawText(QRectF(4, 0, width - 8, height), Qt.AlignmentFlag.AlignCenter, elided)
    finally:
        painter.end()
    if not image.save(path, 'PNG'):
        raise OSError(f'could not save {path}')


def _remove_files(paths):
    for path in paths:
        try:
            Path(path).unlink()
        except OSError:
            pass


class Engine:
    def __init__(self, options, paths, tools):
        self.options = options
        self.paths = paths
        self.tools = tools
        self.serial_filter = list(options.serials)
        self.record_dir = options.record_dir
        self.device_log_dir = options.device_log_dir
        self.log_apps = frozenset(options.log_apps)
        self.log_handovers = {}
        self.queue = queue.Queue()
        self.ui_events = queue.Queue()
        self.finished = threading.Event()
        self.thread = threading.Thread(target=self._run, name='engine', daemon=True)
        self._tick_queued = False
        self._fast_queued = False
        self._queue_lock = threading.Lock()
        self.panel_visible = False
        self.screen_active = False
        self.screen_pending = 0
        self.has_panel = True
        self.arrange_area = None
        self.last_arrange_area = None
        self.arrange_requested_at = None
        self.arrange_reported = False
        self.arrange_retries = 0
        self.auto_arrange = not logic.has_placement_arg(options.scrcpy_args)
        self.window_mover = None
        self.sessions = {}
        self.merges = []
        self.combines = []
        self.labels = []
        self.fps_args = None
        self.combine_handovers = []
        self.combine_encoder = None
        self.stops = []
        self.jobs = []
        self.prop_reads = {}
        self.listing = False
        self.list_stale = False
        self.disconnecting = set()
        self.switching = None
        self.priority_pending = False
        self.connects = []
        self.discovery = None
        self.next_discovery = datetime.now()
        self.discovery_retry = {}
        self.connect_attempts = {}
        self.wifi_seen = set()
        self.last_devices = {}
        self.adb_failed_since = None
        self.discovery_status = 'Wi-Fi scan: waiting'
        self.probe = None
        self.probe_requested = True
        self.scanning = False
        self.scan_found = set()
        self.known_wifi = self._read_known_wifi()
        self.saved_scan_ports = self._read_scan_ports()
        self.delayed_connects = {}
        self.moved_usb = {}
        self.removed_serials = set()
        self.closed_serials = {}
        self.closed_by_user = False
        self.standby = {}
        self.wifi_serials = {}
        self.exiting = False
        self.session_ending = False
        self.open_windows_requested = False
        self.scrcpy_version = ''
        self.screen_recording = False
        self.screen_stop_pending = False
        self.disk_free = -1
        self.disk_checked_dir = None
        self.disk_next_check = 0.0
        self.disk_warned = False
        self.disk_refused_at = 0.0
        self.app_versions = {}
        self.version_scanning = False
        self.version_next_scan = 0.0
        self.snapshot = Snapshot(record_dir=str(self.record_dir), device_log_dir=str(self.device_log_dir))

    def start(self):
        self.thread.start()

    def post(self, action):
        self.queue.put(action)

    def post_tick(self):
        with self._queue_lock:
            if self._tick_queued:
                return
            self._tick_queued = True
        self.queue.put('tick')

    def post_fast(self):
        with self._queue_lock:
            if self._fast_queued:
                return
            self._fast_queued = True
        self.queue.put('fast')

    def request_tick(self):
        self.list_stale = True
        self.post_tick()

    def _run(self):
        try:
            self.adb(['start-server'], 15)
            first = [line for line in run_hidden([self.tools.scrcpy, '--version'], 5, self.tools.env).splitlines()
                     if line.startswith('scrcpy ')]
            match = re.match(r'^scrcpy\s+(\S+)', first[0]) if first else None
            self.scrcpy_version = match.group(1) if match else ''
        except Exception:
            log('ERROR: ' + traceback.format_exc())
        while True:
            item = self.queue.get()
            try:
                if item == 'tick':
                    with self._queue_lock:
                        self._tick_queued = False
                    self.tick()
                elif item == 'fast':
                    with self._queue_lock:
                        self._fast_queued = False
                    if not self.exiting:
                        self.invoke_control_requests()
                        self.update_stops()
                        self.update_part_starts()
                        self.update_disk_space()
                elif item == 'exit':
                    self.stop_monitor()
                elif callable(item):
                    if not self.exiting:
                        item()
            except Exception:
                log('ERROR: ' + traceback.format_exc())
            if self.finished.is_set():
                break
            self.publish()

    def notify(self, message, icon='info'):
        log(message)
        self.ui_events.put(('notify', message, icon))

    def message(self, text, icon='warning'):
        self.ui_events.put(('message', text, icon))

    def record_free_space(self, force=False):
        folder = str(self.record_dir)
        now = time.monotonic()
        if force or now >= self.disk_next_check or folder != self.disk_checked_dir:
            self.disk_free = logic.disk_free(folder)
            self.disk_checked_dir = folder
            self.disk_next_check = now + (10 if self.disk_free >= 0 else 60)
        return self.disk_free

    def update_disk_space(self):
        sessions = [s for s in self.sessions.values() if s.recording]
        screen = self.screen_recording and not self.screen_stop_pending
        if not sessions and not screen:
            self.disk_warned = False
            if self.panel_visible:
                self.record_free_space()
            return
        free = self.record_free_space()
        level = logic.disk_level(free)
        if level == 'critical':
            for session in sessions:
                self.stop_recording(session)
            if screen:
                self.screen_stop_pending = True
            self.disk_warned = False
            self.notify(f'Recording stopped: only {logic.format_bytes(free)} is left in {self.record_dir}. The '
                        'recordings were saved. Free up space or change the recordings folder.', 'error')
        elif level == 'low':
            if not self.disk_warned:
                self.disk_warned = True
                self.notify(f'Low disk space: {logic.format_bytes(free)} left for recordings in {self.record_dir}. '
                            'Recording stops automatically below 500 MB.', 'warning')
        elif level == 'ok':
            self.disk_warned = False

    def confirm(self, text, action):
        self.ui_events.put(('confirm', text, action))

    def adb(self, args, timeout=10):
        return run_hidden([self.tools.adb] + list(args), timeout, on_wait=self.while_waiting)

    def while_waiting(self):
        if threading.current_thread() is self.thread:
            self.update_part_starts()

    def start_job(self, args, timeout, done, env=None, include_stderr=False):
        try:
            job = BackgroundCommand(args, env, include_stderr)
        except OSError as error:
            log(f'{" ".join(args)} failed: {error}')
            self.post(lambda: done(''))
            return None
        self.jobs.append(job)

        def finish(output):
            self.jobs.remove(job)
            done(output)

        def wait():
            output = job.wait(timeout)
            self.post(lambda: finish(output))

        threading.Thread(target=wait, name='adb', daemon=True).start()
        return job

    def stop_jobs(self):
        for job in self.jobs:
            job.kill()
        self.jobs = []

    def read_props(self, serial, names):
        if self.adb_failed_since:
            return None
        now = time.monotonic()
        for name in names:
            read = self.prop_reads.get((serial, name))
            if read and now - read['at'] < 10 + 2 * self.options.poll_seconds:
                continue
            read = self.prop_reads[serial, name] = {'at': now, 'value': None}
            self.start_job([self.tools.adb, '-s', serial, 'shell', 'getprop', name], 5,
                           lambda output, read=read: self.complete_prop(read, output))
        values = [self.prop_reads[serial, name]['value'] for name in names]
        if None in values:
            return None
        for name in names:
            del self.prop_reads[serial, name]
        return values

    def complete_prop(self, read, output):
        read['value'] = output
        self.post_tick()

    def disconnect(self, address, done=None):
        if self.exiting:
            self.adb(['disconnect', address], 5)
            return
        self.disconnecting.add(address)

        def finish(output):
            self.disconnecting.discard(address)
            self.list_stale = True
            if done:
                done()

        self.start_job([self.tools.adb, 'disconnect', address], 5, finish)

    def hold_dropped(self, session, now):
        if (session.last_state != 'device' or session.disconnected or session.user_closed or session.powering_off
                or session.restarting_at):
            return False
        if not session.window_shown or not session.display or session.display.exited:
            return False
        if session.recording and (not session.recorder or session.recorder.exited):
            return False
        return not session.drop_since or _seconds(now - session.drop_since) < 30

    def get_monitored_devices(self, output):
        now = datetime.now()
        devices, error = logic.parse_adb_devices(output), logic.adb_devices_error(output)
        if error:
            if not self.adb_failed_since:
                self.adb_failed_since = now
                log(f'adb devices failed ({error}); keeping the last device list and retrying.')
            return self.last_devices if _seconds(now - self.adb_failed_since) < 30 else {}
        if self.adb_failed_since:
            log(f'adb devices works again after {_seconds(now - self.adb_failed_since):.0f}s.')
            self.adb_failed_since = None
        for address, state in devices.items():
            if state != 'device' or address in self.wifi_seen or not re.match(r'^[^\s:]+:\d+$', address):
                continue
            self.wifi_seen.add(address)
            if address in self.known_wifi[:-1]:
                self.known_wifi.remove(address)
                self.known_wifi.append(address)
                self.save_known_wifi()
        for session in list(self.sessions.values()):
            if session.serial in devices:
                if session.drop_since and devices[session.serial] == 'device':
                    log(f'[{session.serial}] Listed by adb again after {_seconds(now - session.drop_since):.0f}s.')
                    session.drop_since = None
                continue
            if not self.hold_dropped(session, now):
                continue
            if not session.drop_since:
                session.drop_since = now
                log(f'[{session.serial}] Not listed by adb while its window is open; reconnecting.')
            devices[session.serial] = 'device'
        self.last_devices = devices
        return devices

    def record_codec(self):
        codec = 'h264'
        for arg in self.options.record_args:
            match = re.match(r'^--video-codec=(\S+)$', arg)
            if match:
                codec = match.group(1)
        return codec

    def encoder_cache_keys(self, serial, model=None):
        codec = self.record_codec()
        keys = [f'{serial}|{codec}']
        if model and model != serial:
            keys.append(f'model:{model}|{codec}')
        return keys

    def get_cached_encoder(self, serial, model=None):
        cache = read_json(self.paths.encoder_cache, {}) or {}
        if not isinstance(cache, dict):
            return None
        for key in self.encoder_cache_keys(serial, model):
            if cache.get(key):
                return str(cache[key])
        return None

    def set_cached_encoder(self, serial, encoder, model=None):
        cache = read_json(self.paths.encoder_cache, {}) or {}
        if not isinstance(cache, dict):
            cache = {}
        for key in self.encoder_cache_keys(serial, model):
            if encoder:
                cache[key] = encoder
            else:
                cache.pop(key, None)
        try:
            write_json(self.paths.encoder_cache, cache)
        except OSError:
            pass

    def find_software_encoder(self, session):
        search = session.encoder_search = object()
        serial = session.serial
        codec = self.record_codec()

        def listed(output):
            encoder = logic.parse_software_encoder(output, codec)
            if encoder:
                self.complete_encoder_search(session, search, encoder)
                return
            tail = ' | '.join([line for line in output.splitlines() if line][-5:])
            log(f'[{serial}] Could not list encoders: {tail}')
            self.start_job([self.tools.adb, '-s', serial, 'shell', 'getprop', 'ro.build.version.sdk'], 5, answered)

        def answered(sdk):
            encoder = logic.known_software_encoder(codec, int(sdk) if sdk.isdecimal() else 0)
            self.complete_encoder_search(session, search, encoder)

        self.start_job([self.tools.scrcpy, '-s', serial, '--list-encoders'], 30, listed, self.tools.env, True)

    def complete_encoder_search(self, session, search, encoder):
        if session.encoder_search is not search:
            return
        session.encoder_search = None
        if encoder:
            session.software_encoder = encoder
            self.set_cached_encoder(session.serial, encoder, session.name)
            session.next_record_attempt = datetime.now()
            log(f'[{session.serial}] Hardware encoder busy; recording with software encoder {encoder}.')
        else:
            session.recorder_failures += 1
            session.next_record_attempt = datetime.now() + timedelta(seconds=min(5 * session.recorder_failures, 30))
            log(f'[{session.serial}] Hardware encoder busy and no software encoder found yet; retrying.')
        self.post_tick()

    def test_video_file(self, path):
        try:
            if Path(path).stat().st_size < 1024:
                return False
        except OSError:
            return False
        if not self.tools.ffprobe or self.session_ending:
            return True
        output = run_hidden([self.tools.ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of',
                             'default=nw=1:nk=1', str(path)], 30).strip()
        if output == 'N/A':
            return bool(run_hidden([self.tools.ffprobe, '-v', 'error', '-select_streams', 'v:0', '-read_intervals',
                                    '%+#1', '-show_entries', 'packet=size', '-of', 'default=nw=1:nk=1', str(path)],
                                   30).strip())
        try:
            return float(output) > 0
        except ValueError:
            return False

    def new_session(self, serial):
        port = logic.free_port_block([s.port for s in self.sessions.values()], self.options.port_base)
        encoder = self.get_cached_encoder(serial) if self.options.record_encoder == 'auto' else None
        control = str(self.paths.control / f'{safe_name(serial)}.state')
        session = Session(serial, port, control, encoder, self.options.record)
        self.sessions[serial] = session
        self.set_record_state(session)
        return session

    def set_state(self, session, state):
        if state == session.last_state:
            return
        log(f'[{session.serial}] adb state: {state}')
        for key in [k for k in self.prop_reads if k[0] == session.serial]:
            del self.prop_reads[key]
        if state == 'device':
            self.wifi_serials.pop(session.serial, None)
            session.restarting_at = None
            session.powering_off = False
        session.next_ready_check = 0
        session.last_state = state

    def set_record_state(self, session):
        try:
            Path(session.control_path).write_text('1' if session.recording else '0', encoding='ascii')
        except OSError as error:
            log(f'[{session.serial}] Could not write {session.control_path}: {error}')

    def invoke_control_requests(self):
        for session in list(self.sessions.values()):
            path = Path(session.control_path + '.request')
            if not path.exists():
                continue
            try:
                request = path.read_text(encoding='utf-8', errors='replace').strip()
                path.unlink()
            except OSError:
                continue
            log(f'[{session.serial}] Record button: {request}')
            if request == 'start':
                if logic.disk_level(self.record_free_space(True)) in ('low', 'critical'):
                    self.ui_events.put(('record_request', session.serial))
                else:
                    self.start_recording(session)
            elif request == 'stop':
                self.stop_recording(session)
            self.set_record_state(session)

    def test_device_ready(self, session, devices):
        if devices.get(session.serial) != 'device' or time.monotonic() < session.next_ready_check:
            return False
        values = self.read_props(session.serial, ['sys.boot_completed'] + ([] if session.name else ['ro.product.model']))
        if not values:
            return False
        if values[0] != '1':
            session.next_ready_check = time.monotonic() + 0.8 * self.options.poll_seconds
            return False
        if not session.booted_at:
            session.booted_at = datetime.now()
        if not session.name:
            model = values[1]
            session.name = model or session.serial
            session.title = f'{model} ({session.serial})' if model else session.serial
        return True

    def stop_orphan_servers(self, serial):
        pattern = re.compile(r'"?-s"?\s+"?' + re.escape(serial) + r'"?\s+"?shell"?\s.*app_process.*scid=([0-9a-f]+)')
        try:
            processes = list_processes()
        except Exception:
            return
        by_pid = {p[0]: p for p in processes}
        for pid, ppid, command in processes:
            if not IS_WINDOWS:
                first = command.split(None, 1)[0] if command.strip() else ''
                if Path(first).name != 'adb':
                    continue
            match = pattern.search(command)
            if not match:
                continue
            if IS_WINDOWS:
                orphan = not pid_alive(ppid)
            else:
                parent = by_pid.get(ppid)
                orphan = ppid <= 1 or not parent or 'scrcpy' not in parent[2]
            if not orphan:
                continue
            scid = match.group(1)
            log(f'[{serial}] Killing orphaned scrcpy server (adb pid {pid}).')
            kill_tree(pid)
            for line in self.adb(['forward', '--list'], 5).splitlines():
                forward = re.match(r'^\S+\s+(tcp:\d+)\s+localabstract:scrcpy_' + scid + r'$', line.strip())
                if forward:
                    self.adb(['-s', serial, 'forward', '--remove', forward.group(1)], 5)

    def start_scrcpy(self, args, log_file):
        return ScrcpyProcess([self.tools.scrcpy] + args, str(log_file), self.tools.env)

    def start_display(self, session):
        scrcpy_args = self.options.scrcpy_args
        args = ['-s', session.serial, '--reconnect', f'--record-control={session.control_path}']
        if not any(a.startswith('--window-title') for a in scrcpy_args):
            args.append(f'--window-title={session.title}')
        if not logic.has_port_arg(scrcpy_args):
            args.append(f'--port={session.port}:{session.port + 1}')
        args += scrcpy_args
        log_file = self.paths.logs / f'{session.safe_serial}-display.log'
        self.stop_orphan_servers(session.serial)
        log(f'[{session.serial}] Starting scrcpy window: {subprocess.list2cmdline(args)}')
        session.display = self.start_scrcpy(args, log_file)
        session.display_started_at = datetime.now()
        session.window_shown = False
        session.next_wake = datetime.now() + timedelta(seconds=5)

    def update_display(self, session, devices, ready):
        now = datetime.now()
        if session.display:
            if not session.display.exited:
                if session.window_shown:
                    return
                if session.display.shown:
                    session.window_shown = True
                    self.request_arrange()
                    return
                if now >= session.next_wake:
                    session.next_wake = now + timedelta(seconds=10)
                    log(f'[{session.serial}] No video yet; waking the device screen.')
                    self.start_job([self.tools.adb, '-s', session.serial, 'shell', 'case $(dumpsys power) in *mWakefulness=Asleep*|*mWakefulness=Dozing*) input keyevent KEYCODE_POWER;; esac'],
                                   3, lambda output: None)
                return
            exit_code = session.display.returncode
            ran = _seconds(now - session.display_started_at)
            session.display = None
            if session.window_shown:
                self.request_arrange()
            session.window_shown = False
            session.natural_size = 0
            if exit_code == 0:
                log(f'[{session.serial}] scrcpy window closed by user; removed from the list.')
                self.remove_device(session, user_closed=True)
                self.closed_by_user = True
                return
            if ran >= 30:
                session.display_failures = 0
            session.display_failures += 1
            delay = 2 if exit_code == 2 else min(5 * session.display_failures, 30)
            session.next_display_attempt = now + timedelta(seconds=delay)
            log(f'[{session.serial}] scrcpy window exited with code {exit_code}; retrying in {delay}s '
                f'(log: {self.paths.logs / (session.safe_serial + "-display.log")}).')
        if now < session.next_display_attempt:
            return
        if ready[0] is None:
            ready[0] = self.test_device_ready(session, devices)
        if not ready[0]:
            return
        try:
            self.start_display(session)
        except Exception as error:
            session.display_failures += 1
            session.next_display_attempt = now + timedelta(seconds=min(5 * session.display_failures, 30))
            log(f'[{session.serial}] Failed to start scrcpy: {error}')

    def request_arrange(self):
        if self.auto_arrange and not self.arrange_requested_at:
            self.arrange_requested_at = datetime.now()

    def update_arrange(self):
        if not self.arrange_requested_at:
            return
        opening = [s for s in self.sessions.values() if s.display and not s.window_shown and not s.display.exited]
        if opening and _seconds(datetime.now() - self.arrange_requested_at) < 10:
            return
        self.arrange_windows()

    def arrange_windows(self, manual=False):
        self.arrange_requested_at = None
        if self.window_mover is None:
            self.window_mover = windowing.create_mover()
        mover = self.window_mover
        if not mover.available():
            if mover.reason and (manual or not self.arrange_reported):
                self.arrange_reported = True
                log(f'Cannot arrange device windows: {mover.reason}')
                if manual:
                    mover.request_access()
                    self.message(f'Cannot arrange device windows: {mover.reason}', 'info')
            return
        area = self.arrange_area
        sessions = sorted((s for s in self.sessions.values() if s.display and s.window_shown and not s.display.exited),
                          key=lambda s: s.title.casefold())
        if not area or not sessions:
            return
        try:
            try:
                windows = mover.find_windows([s.display.pid for s in sessions])
                missing = [s for s in sessions if s.display.pid not in windows]
                if missing and not manual and self.arrange_retries < 2:
                    self.arrange_retries += 1
                    self.arrange_requested_at = datetime.now()
                    return
                self.arrange_retries = 0
                targets, items = [], []
                for session in sessions:
                    window = windows.get(session.display.pid)
                    if not window:
                        continue
                    _, _, outer_width, outer_height = window.outer
                    client_width, client_height = window.client
                    if not session.natural_size:
                        session.natural_size = max(client_width, client_height)
                    aspect = client_width / client_height
                    targets.append(window)
                    items.append({'aspect': aspect, 'frame_width': outer_width - client_width,
                                  'frame_height': outer_height - client_height,
                                  'max_height': session.natural_size / max(1, aspect)})
                if not items:
                    return
                self.last_arrange_area = area
                rects = logic.window_layout(area, items)
                if not rects:
                    return
                for window, rect in zip(targets, rects):
                    mover.move(window, rect)
            finally:
                mover.close()
            log(f'Arranged {len(targets)} device window(s).')
        except Exception as error:
            log(f'Failed to arrange device windows: {error}')

    def start_recording(self, session):
        if session.recording or session.user_closed or session.serial in self.standby:
            return
        if logic.disk_level(self.record_free_space()) == 'critical':
            if time.monotonic() - self.disk_refused_at >= 10:
                self.disk_refused_at = time.monotonic()
                self.notify(f'Recording not started: less than 500 MB is free in {self.record_dir}. Free up space or '
                            'change the recordings folder.', 'error')
            self.set_record_state(session)
            return
        session.recording = True
        session.recording_started_at = datetime.now()
        session.record_clock = logic.RecordClock()
        session.record_clock.request()
        session.recording_base = None
        session.parts = []
        session.recorder_failures = 0
        session.next_record_attempt = datetime.now()
        self.set_record_state(session)
        for old in self.paths.logs.glob(f'{session.safe_serial}-record*.log'):
            try:
                old.unlink()
            except OSError:
                pass
        self.notify(f'Recording requested for {session.title}.')
        self.post_tick()

    def start_recorder_part(self, session):
        if not session.recording_base:
            device_name = safe_name(session.name or '') or session.safe_serial
            folder = Path(self.record_dir) / device_name
            folder.mkdir(parents=True, exist_ok=True)
            stem = f'Screen_Recording_{device_name}_{session.recording_started_at:%Y%m%d_%H%M%S}'
            base = folder / stem
            suffix = 2
            while (Path(f'{base}.mp4').exists() or Path(f'{base}_part01.mp4').exists()
                   or any(s is not session and s.recording_base == str(base) for s in self.sessions.values())):
                base = folder / f'{stem}_{suffix}'
                suffix += 1
            session.recording_base = str(base)
        if self.options.record_encoder == 'auto' and not session.software_encoder:
            session.software_encoder = self.get_cached_encoder(session.serial, session.name)
        number = len(session.parts) + 1
        part = f'{session.recording_base}_part{number:02d}.mp4'
        args = ['-s', session.serial, '--no-window', '--no-playback', '--no-control', f'--record={part}',
                '--record-format=mp4']
        if self.options.record_encoder != 'auto':
            args.append(f'--video-encoder={self.options.record_encoder}')
        elif session.software_encoder:
            args.append(f'--video-encoder={session.software_encoder}')
        if not logic.has_port_arg(self.options.record_args):
            args.append(f'--port={session.port + 2}:{session.port + 3}')
        args += self.options.record_args
        session.recorder_log = str(self.paths.logs / f'{session.safe_serial}-record-part{number:02d}.log')
        self.stop_orphan_servers(session.serial)
        log(f'[{session.serial}] Starting recorder: {subprocess.list2cmdline(args)}')
        session.recorder = self.start_scrcpy(args, session.recorder_log)
        session.recorder_started_at = datetime.now()
        session.codec_error_at = None
        session.recorder_part = part
        session.parts.append(part)
        if session.combine_member:
            session.part_starts[part] = session.recorder_started_at
        session.part_start_pending = True

    def update_part_starts(self):
        for session in [s for s in list(self.sessions.values()) if s.recorder]:
            if not session.part_start_pending:
                if session.recorder.exited:
                    session.record_clock.stop()
                continue
            part = session.recorder_part
            try:
                if Path(part).stat().st_size > 0:
                    if part in session.part_starts:
                        session.part_starts[part] = datetime.now()
                    session.record_clock.start()
                    if session.combine_member:
                        session.combine_member['group']['clock'].start()
                    session.part_start_pending = False
            except FileNotFoundError:
                pass
            except OSError:
                session.part_start_pending = False

    def test_encoder_failure(self, session):
        if self.options.record_encoder != 'auto' or session.software_encoder:
            return False
        if not session.codec_error_at:
            if _seconds(datetime.now() - session.recorder_started_at) > 60:
                return False
            try:
                if 'CodecException' not in Path(session.recorder_log).read_text(encoding='utf-8', errors='replace'):
                    return False
            except OSError:
                return False
            session.codec_error_at = datetime.now()
        if not session.recorder.exited and _seconds(datetime.now() - session.codec_error_at) < 5:
            return False
        return not self.test_video_file(session.recorder_part)

    def remove_recorder_part(self, session):
        if session.recorder_part in session.parts:
            session.parts.remove(session.recorder_part)
        try:
            Path(session.recorder_part).unlink()
        except OSError:
            pass
        session.record_clock.discard()
        session.record_clock.request()
        session.part_start_pending = False

    def update_recorder(self, session, devices, ready):
        now = datetime.now()
        if session.recorder:
            recorder = session.recorder
            encoder_failed = self.test_encoder_failure(session)
            stalled = (not encoder_failed and not recorder.exited
                       and _seconds(now - session.recorder_started_at) > 20 and not Path(session.recorder_part).exists())
            if not recorder.exited and not encoder_failed and not stalled:
                return
            if not recorder.exited:
                kill_tree(recorder.pid)
                recorder.wait(5)
            exit_code = recorder.returncode if recorder.exited else -1
            ran = _seconds(now - session.recorder_started_at)
            session.recorder = None
            if not stalled and not encoder_failed:
                session.record_clock.commit()
                session.part_start_pending = False
            if stalled:
                self.remove_recorder_part(session)
                session.recorder_failures += 1
                session.next_record_attempt = now + timedelta(seconds=min(3 * session.recorder_failures, 30))
                log(f'[{session.serial}] Recorder did not start recording within 20s; retrying.')
            elif encoder_failed:
                self.remove_recorder_part(session)
                self.find_software_encoder(session)
            elif exit_code == 1:
                if ran >= 30:
                    session.recorder_failures = 0
                session.recorder_failures += 1
                if session.recorder_failures == 5:
                    if session.software_encoder:
                        session.software_encoder = None
                        self.set_cached_encoder(session.serial, None, session.name)
                    self.notify(f'Recording for {session.title} keeps failing; still retrying '
                                f'(log: {session.recorder_log}).', 'warning')
                session.next_record_attempt = now + timedelta(seconds=min(3 * session.recorder_failures, 30))
                log(f'[{session.serial}] Recorder failed (code {exit_code}); retrying.')
            else:
                session.booted_at = None
                session.next_record_attempt = now
                log(f'[{session.serial}] Recorder exited with code {exit_code}; recording resumes in a new part when '
                    f'the device is ready.')
        if not session.recording or session.stopping or session.encoder_search or now < session.next_record_attempt:
            return
        if not session.display or _seconds(now - session.display_started_at) < 5:
            return
        if ready[0] is None:
            ready[0] = self.test_device_ready(session, devices)
        if not ready[0]:
            return
        if not session.booted_at or _seconds(now - session.booted_at) < 4:
            return
        try:
            self.start_recorder_part(session)
        except Exception as error:
            session.recorder_failures += 1
            session.next_record_attempt = now + timedelta(seconds=5 * session.recorder_failures)
            log(f'[{session.serial}] Failed to start recorder: {error}')
            if session.recorder_failures == 1:
                self.notify(f'Could not start recording {session.title}; trying again. {error}', 'warning')

    def stop_recording(self, session):
        if not session.recording:
            return
        session.recording = False
        self.set_record_state(session)
        stop = {'session': session, 'recorder': session.recorder, 'helper': None,
                'deadline': datetime.now() + timedelta(seconds=30), 'killed': False, 'title': session.title,
                'base': session.recording_base, 'parts': list(session.parts), 'member': session.combine_member,
                'starts': session.part_starts}
        session.recorder = None
        session.parts = []
        session.combine_member = None
        session.part_starts = {}
        session.part_start_pending = False
        session.stopping = True
        if stop['recorder'] and not stop['recorder'].exited:
            stop['helper'] = send_interrupt(stop['recorder'].process)
        self.stops.append(stop)
        self.update_stops()

    def update_stops(self, timeout=0):
        deadline = time.monotonic() + timeout
        while True:
            for stop in list(self.stops):
                now = datetime.now()
                helper = stop['helper']
                if helper and helper.poll() is not None:
                    stop['helper'] = None
                recorder = stop['recorder']
                if recorder and not recorder.exited:
                    if now < stop['deadline']:
                        continue
                    if not stop['killed']:
                        log(f'Process {recorder.pid} did not stop gracefully; killing it.')
                        kill_tree(recorder.pid)
                        stop['killed'] = True
                        stop['deadline'] = now + timedelta(seconds=5)
                        continue
                if stop['helper']:
                    kill_process(stop['helper'])
                self.stops.remove(stop)
                if not any(s['session'] is stop['session'] for s in self.stops):
                    stop['session'].stopping = False
                self.complete_recording(stop['title'], stop['base'], stop['parts'], stop['member'], stop['starts'])
            if not self.stops or time.monotonic() >= deadline:
                break
            time.sleep(0.2)

    def complete_recording(self, title, base, all_parts, member=None, part_starts=None):
        parts = [p for p in all_parts if p and self.test_video_file(p)]
        for part in all_parts:
            if part and part not in parts:
                try:
                    Path(part).unlink()
                except OSError:
                    pass
        segments = self.combine_segments(parts, part_starts) if member else []
        if not base or not parts:
            self.notify(f'Recording stopped for {title}; nothing was recorded.')
            if member:
                self.complete_combine_member(member, [])
            return
        output = f'{base}.mp4'
        if len(parts) == 1:
            try:
                Path(parts[0]).replace(output)
                self.add_recording_header(title, output, member['group'] if member else None)
                for segment in segments:
                    segment['path'] = output
            except OSError as error:
                self.notify(f'Could not save {output}: {error}', 'warning')
            if member:
                self.complete_combine_member(member, segments)
            return
        if not self.tools.ffmpeg:
            self.notify(f'Recording saved in {len(parts)} parts next to {output} (ffmpeg not found to join them).')
            if member:
                self.complete_combine_member(member, segments)
            return
        steps = []
        temps = []
        for part in parts:
            temp = re.sub(r'\.mp4$', '_fixed.mp4', part)
            steps.append(['-hide_banner', '-loglevel', 'error', '-y', '-i', part, '-map', '0:v?', '-map', '0:a?',
                          '-c', 'copy', temp])
            temps.append(temp)
        list_file = self.paths.state / f'concat-{uuid.uuid4().hex}.txt'
        lines = ["file '" + temp.replace("'", "'\\''") + "'" for temp in temps]
        list_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        steps.append(['-hide_banner', '-loglevel', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', str(list_file),
                      '-c', 'copy', '-movflags', '+faststart', output])
        merge = {'process': None, 'steps': steps, 'parts': parts, 'temps': temps, 'output': output,
                 'list_file': list_file, 'member': member, 'segments': segments, 'title': title}
        try:
            merge['process'] = self.start_merge_step(merge)
        except OSError as error:
            log(f'Failed to start ffmpeg: {error}')
        self.merges.append(merge)
        log(f'Joining {len(parts)} parts into {output}')

    def post_screen_recording(self, base, parts):
        with self._queue_lock:
            self.screen_pending += 1
        self.post(lambda: self.complete_screen_recording(base, parts))

    def complete_screen_recording(self, base, all_parts):
        try:
            self._complete_screen_recording(base, all_parts)
        finally:
            with self._queue_lock:
                self.screen_pending -= 1

    def _complete_screen_recording(self, base, all_parts):
        parts = []
        for part in all_parts:
            if self.test_video_file(part):
                parts.append(part)
                continue
            try:
                Path(part).unlink()
            except OSError:
                pass
        if not parts:
            self.notify('Screen recording stopped; nothing was recorded.')
            return
        output = f'{base}.mp4'
        list_file = self.paths.state / f'concat-{uuid.uuid4().hex}.txt'
        sizes = [self.video_size(part) for part in parts] if self.tools.ffprobe and len(parts) > 1 else []
        encoder = self.get_combine_encoder_args() if len(set(sizes)) > 1 else []
        steps, lines = logic.screen_merge_steps(parts, sizes, list_file, output, encoder)
        if lines:
            list_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        merge = {'process': None, 'steps': steps, 'parts': parts, 'temps': [], 'output': output,
                 'list_file': list_file, 'member': None, 'segments': [], 'title': ''}
        try:
            merge['process'] = self.start_merge_step(merge)
        except OSError as error:
            log(f'Failed to start ffmpeg: {error}')
        self.merges.append(merge)
        log(f'Saving the screen recording ({len(parts)} part(s)) to {output}')

    def start_merge_step(self, merge):
        args = merge['steps'].pop(0)
        return subprocess.Popen([self.tools.ffmpeg] + args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **hidden_kwargs())

    def update_merges(self, timeout=0):
        deadline = time.monotonic() + timeout
        for merge in list(self.merges):
            exit_code = -1
            while merge['process']:
                try:
                    merge['process'].wait(max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    break
                exit_code = merge['process'].returncode
                merge['process'] = None
                if exit_code != 0 or not merge['steps']:
                    break
                try:
                    merge['process'] = self.start_merge_step(merge)
                except OSError as error:
                    exit_code = -1
                    log(f'Failed to start ffmpeg: {error}')
            if merge['process']:
                continue
            self.merges.remove(merge)
            for path in [merge['list_file']] + merge['temps']:
                try:
                    Path(path).unlink()
                except OSError:
                    pass
            if exit_code == 0 and not merge['steps'] and self.test_video_file(merge['output']):
                if not self.options.keep_parts:
                    for part in merge['parts']:
                        try:
                            Path(part).unlink()
                        except OSError:
                            pass
                self.add_recording_header(merge['title'], merge['output'],
                                          merge['member']['group'] if merge['member'] else None)
                if merge['member']:
                    position = 0.0
                    for segment in merge['segments']:
                        segment['path'] = merge['output']
                        segment['position'] = position
                        position += segment['duration']
                    self.complete_combine_member(merge['member'], merge['segments'])
            else:
                try:
                    Path(merge['output']).unlink()
                except OSError:
                    pass
                self.notify(f'Could not join recording parts (ffmpeg exit code {exit_code}); the parts were kept '
                            f'next to {merge["output"]}.', 'warning')
                if merge['member']:
                    self.complete_combine_member(merge['member'], merge['segments'])

    def video_duration(self, path, timeout=30):
        if not self.tools.ffprobe:
            return 0.0
        output = run_hidden([self.tools.ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of',
                             'default=nw=1:nk=1', str(path)], timeout).strip()
        try:
            return float(output)
        except ValueError:
            return 0.0

    def saved_text(self, text, path):
        length = 0.0 if self.session_ending else self.video_duration(path, 3)
        return f'{text}: {path}' + (f' ({logic.format_elapsed(length)})' if length > 0 else '')

    def video_size(self, path):
        output = run_hidden([self.tools.ffprobe, '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                             'stream=width,height', '-of', 'csv=p=0:s=x', str(path)], 30).strip()
        match = re.match(r'^(\d+)x(\d+)', output)
        if match and int(match.group(1)) > 0 and int(match.group(2)) > 0:
            return int(match.group(1)), int(match.group(2))
        return 1080, 1920

    def combine_segments(self, parts, part_starts):
        return [{'path': part, 'position': 0.0, 'duration': self.video_duration(part),
                 'start': (part_starts or {}).get(part)} for part in parts]

    def start_combined_recording(self, serials):
        group = {'requested_at': datetime.now(), 'members': [], 'finished': False, 'area': self.last_arrange_area,
                 'clock': logic.RecordClock()}
        group['clock'].request()
        started = []
        candidates = [self.sessions[s] for s in serials if s in self.sessions]
        for session in sorted(candidates, key=lambda s: s.title.lower()):
            if session.recording or session.stopping:
                continue
            self.start_recording(session)
            if not session.recording:
                continue
            member = {'group': group, 'title': session.title, 'segments': [], 'open': 1, 'done': False,
                      'natural': session.natural_size}
            group['members'].append(member)
            session.combine_member = member
            session.part_starts = {}
            session.part_start_pending = False
            started.append(session)
        if len(group['members']) >= 2:
            self.notify(f'Combined recording started for {len(group["members"])} devices. One video with all screens '
                        f'is saved after they all stop.')
            return
        group['finished'] = True
        for session in started:
            session.combine_member = None
        if started:
            self.notify(f'Record combined needs at least two devices; recording {started[0].title} on its own.')

    def complete_combine_member(self, member, segments):
        try:
            if member['done']:
                return
            member['segments'] += [s for s in segments if s and s['path'] and s['duration'] > 0]
            member['open'] -= 1
            if member['open'] > 0:
                return
            member['done'] = True
            group = member['group']
            if group['finished'] or any(not m['done'] for m in group['members']):
                return
            group['finished'] = True
            if not self.tools.ffmpeg or not self.tools.ffprobe:
                self.notify('Combined recording skipped: ffmpeg was not found. Each device recording was saved.',
                            'warning')
                return
            recorded = [m for m in group['members'] if m['segments']]
            if len(recorded) < 2:
                self.notify('Combined recording skipped: fewer than two devices recorded video. Each device '
                            'recording was saved.')
                return
            self.start_combine(group, recorded)
        except Exception:
            log('Combined recording failed: ' + traceback.format_exc())
            self.notify('Could not create the combined recording. Each device recording was saved.', 'warning')

    def join_combine_handover(self, session):
        for handover in [h for h in self.combine_handovers if h['session'] is session]:
            self.combine_handovers.remove(handover)
            member = handover['member']
            if session.recording and not session.combine_member and not member['group']['finished']:
                session.combine_member = member
                session.part_starts = {}
            else:
                self.complete_combine_member(member, [])

    def update_combine_handovers(self, release_all=False):
        now = datetime.now()
        for handover in list(self.combine_handovers):
            if not release_all and (now - handover['at']).total_seconds() < 60:
                continue
            self.combine_handovers.remove(handover)
            log(f'[{handover["session"].serial}] Recording did not continue over USB; the combined recording keeps '
                f'the Wi-Fi part only.')
            self.complete_combine_member(handover['member'], [])

    def combine_active(self):
        return bool(self.combines or self.combine_handovers
                    or any(s.combine_member for s in list(self.sessions.values()))
                    or any(s.get('member') for s in self.stops) or any(m.get('member') for m in self.merges))

    def get_combine_encoder_args(self):
        if not self.combine_encoder:
            encoders = run_hidden([self.tools.ffmpeg, '-hide_banner', '-encoders'], 15)
            args = logic.combine_encoder_args(encoders)
            if not encoders:
                return args
            self.combine_encoder = args
        return self.combine_encoder

    def start_combine(self, group, members):
        t0 = None
        for member in members:
            for segment in member['segments']:
                if not segment['start']:
                    segment['start'] = group['requested_at']
                if t0 is None or segment['start'] < t0:
                    t0 = segment['start']
        sizes = [self.video_size(m['segments'][0]['path']) for m in members]
        folder = Path(self.record_dir) / 'Combined'
        folder.mkdir(parents=True, exist_ok=True)
        stem = f'Screen_Recording_Combined_{group["requested_at"]:%Y%m%d_%H%M%S}'
        output = folder / f'{stem}.mp4'
        suffix = 2
        while output.exists() or any(c['output'] == str(output) for c in self.combines):
            output = folder / f'{stem}_{suffix}.mp4'
            suffix += 1
        temp = str(output)[:-4] + '_combining.mp4'
        layout = logic.combine_layout(sizes, [m.get('natural', 0) for m in members], group.get('area'))
        _, _, header_h, tiles = layout
        headers = []
        stamp = f'{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}'
        for number, member in enumerate(members):
            path = str(self.paths.logs / f'combine-{stamp}-header{number + 1}.png')
            try:
                new_combine_header(member['title'], tiles[number][2], header_h, path)
                headers.append(path)
            except Exception as error:
                log(f'Could not create the combined recording header for {member["title"]}: {error}')
                _remove_files(headers)
                headers = []
                break
        args, total, count = logic.combine_command([m['segments'] for m in members], layout, t0,
                                                   self.get_combine_encoder_args(), temp, headers)
        if IS_WINDOWS and len(subprocess.list2cmdline(args)) > 30000:
            _remove_files(headers)
            self.notify('Combined recording skipped: too many recording parts. Each device recording was saved.',
                        'warning')
            return
        log_file = self.paths.logs / f'combine-{datetime.now():%Y%m%d_%H%M%S}.log'
        env = dict(os.environ)
        env['FFREPORT'] = 'file=' + str(log_file).replace('\\', '/').replace(':', '\\:') + ':level=16'
        kwargs = hidden_kwargs()
        if IS_WINDOWS:
            kwargs['creationflags'] |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
        try:
            process = subprocess.Popen([self.tools.ffmpeg] + args, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, **kwargs)
        except Exception:
            _remove_files(headers)
            raise
        if not IS_WINDOWS:
            try:
                os.setpriority(os.PRIO_PROCESS, process.pid, 10)
            except OSError:
                pass
        sources = {s['path'] for m in members for s in m['segments']}
        self.combines.append({'process': process, 'output': str(output), 'temp': temp, 'log': str(log_file),
                              'headers': headers, 'sources': sources, 'size': -1, 'progress_at': time.monotonic()})
        log(f'Combining {len(members)} device recordings ({count} part(s), {logic.format_seconds(total)}s) into '
            f'{output} (log: {log_file})')
        self.notify(f'Combining {len(members)} device recordings into one video...')

    def update_combines(self, timeout=0):
        deadline = time.monotonic() + timeout
        for combine in list(self.combines):
            process = combine['process']
            try:
                process.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    size = Path(combine['temp']).stat().st_size
                except OSError:
                    size = 0
                if size != combine['size']:
                    combine['size'] = size
                    combine['progress_at'] = time.monotonic()
                    continue
                if time.monotonic() - combine['progress_at'] < 300:
                    continue
                log('Combined recording made no progress for 5 minutes; stopping ffmpeg.')
                kill_tree(process.pid)
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    pass
            exit_code = process.returncode if process.returncode is not None else -1
            self.combines.remove(combine)
            _remove_files(combine['headers'])
            if exit_code == 0 and self.test_video_file(combine['temp']):
                try:
                    Path(combine['temp']).replace(combine['output'])
                    try:
                        Path(combine['log']).unlink()
                    except OSError:
                        pass
                    self.notify(self.saved_text('Combined recording saved', combine['output']))
                except OSError as error:
                    self.notify(f'Combined recording saved as {combine["temp"]} (could not rename it: {error}).',
                                'warning')
            else:
                try:
                    Path(combine['temp']).unlink()
                except OSError:
                    pass
                self.notify(f'Could not create the combined recording (ffmpeg exit code {exit_code}; log: '
                            f'{combine["log"]}). Each device recording was saved.', 'warning')

    def stop_combines(self):
        for combine in list(self.combines):
            process = combine['process']
            try:
                if process.poll() is None:
                    kill_tree(process.pid)
                    process.wait(5)
            except Exception:
                pass
            self.combines.remove(combine)
            try:
                Path(combine['temp']).unlink()
            except OSError:
                pass
            _remove_files(combine['headers'])
            log(f'Combined recording {combine["output"]} cancelled at exit; each device recording was saved.')
            self.notify('The combined recording was not finished before exit and was cancelled. Each device '
                        'recording was saved.', 'warning')

    def add_recording_header(self, title, path, group=None):
        if not title:
            self.notify(self.saved_text('Screen recording saved', path))
            return
        if not self.tools.ffmpeg or not self.tools.ffprobe:
            self.notify(self.saved_text('Recording saved', path))
            return
        self.labels.append({'title': title, 'path': path, 'group': group, 'process': None,
                            'temp': re.sub(r'\.mp4$', '_labeling.mp4', path), 'header': None, 'size': -1,
                            'progress_at': time.monotonic()})

    def label_ready(self, label):
        if label['group'] and not label['group']['finished']:
            return False
        return not any(label['path'] in c.get('sources', ()) for c in self.combines)

    def get_fps_args(self):
        if not self.fps_args:
            text = run_hidden([self.tools.ffmpeg, '-version'], 15)
            args = logic.fps_passthrough_args(text)
            if not text:
                return args
            self.fps_args = args
        return self.fps_args

    def start_label(self, label):
        width, height, header_h = logic.label_layout(*self.video_size(label['path']))
        label['header'] = str(self.paths.logs / f'label-{uuid.uuid4().hex}.png')
        new_combine_header(label['title'], width, header_h, label['header'])
        args = logic.label_command(label['path'], label['header'], width, height, header_h,
                                   self.get_combine_encoder_args(), self.get_fps_args(), label['temp'])
        kwargs = hidden_kwargs()
        if IS_WINDOWS:
            kwargs['creationflags'] |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
        label['process'] = subprocess.Popen([self.tools.ffmpeg] + args, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
        if not IS_WINDOWS:
            try:
                os.setpriority(os.PRIO_PROCESS, label['process'].pid, 10)
            except OSError:
                pass
        label['progress_at'] = time.monotonic()
        log(f'Adding the device name header to {label["path"]}')

    def complete_label(self, label, exit_code):
        if label in self.labels:
            self.labels.remove(label)
        process = label['process']
        if process:
            try:
                if process.poll() is None:
                    kill_tree(process.pid)
                    process.wait(5)
            except Exception:
                pass
            label['process'] = None
        if label['header']:
            _remove_files([label['header']])
        labeled = False
        if exit_code == 0 and self.test_video_file(label['temp']):
            try:
                Path(label['temp']).replace(label['path'])
                labeled = True
            except OSError as error:
                log(f'Could not replace {label["path"]} with the version that has the device name header: {error}')
        else:
            log(f'Could not add the device name header to {label["path"]} (ffmpeg exit code {exit_code}); the '
                f'recording was kept without it.')
        _remove_files([label['temp']])
        if labeled:
            self.notify(self.saved_text('Recording saved', label['path']))
        else:
            self.notify(self.saved_text('Recording saved without the device name header', label['path']))

    def update_labels(self, timeout=0, force=False):
        deadline = time.monotonic() + timeout
        while self.labels:
            label = next((item for item in self.labels if item['process']), None)
            if not label:
                label = next((item for item in self.labels if force or self.label_ready(item)), None)
                if not label:
                    return
                try:
                    self.start_label(label)
                except Exception as error:
                    log(f'Could not start adding the device name header to {label["path"]}: {error}')
                    self.complete_label(label, -1)
                    continue
            process = label['process']
            try:
                process.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    size = Path(label['temp']).stat().st_size
                except OSError:
                    size = 0
                if size != label['size']:
                    label['size'] = size
                    label['progress_at'] = time.monotonic()
                    return
                if time.monotonic() - label['progress_at'] < 300:
                    return
                log(f'Adding the device name header to {label["path"]} made no progress for 5 minutes; stopping '
                    f'ffmpeg.')
                kill_tree(process.pid)
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    pass
            self.complete_label(label, process.returncode if process.returncode is not None else -1)

    def stop_labels(self):
        for label in list(self.labels):
            self.labels.remove(label)
            process = label['process']
            try:
                if process and process.poll() is None:
                    kill_tree(process.pid)
                    process.wait(5)
            except Exception:
                pass
            _remove_files([label['temp']] + ([label['header']] if label['header'] else []))
            log(f'Device name header for {label["path"]} cancelled at exit; the recording was kept without it.')
            self.notify(f'Recording saved without the device name header: {label["path"]}')

    def target_sessions(self, serials=()):
        active = [s for s in self.sessions.values() if not s.user_closed and s.serial not in self.standby]
        if not serials:
            return active
        return [s for s in active if s.serial in serials]

    def start_connect(self, address, manual):
        if any(job.address == address for job in self.connects):
            return
        try:
            job = BackgroundCommand([self.tools.adb, 'connect', address])
        except OSError as error:
            log(f'adb connect {address} failed: {error}')
            return
        job.address = address
        job.manual = manual
        self.connects.append(job)

    def update_connects(self, devices):
        for job in list(self.connects):
            if job.value is None:
                job.value = job.complete()
                if job.value is None:
                    continue
                log(f'adb connect {job.address}: {job.value}')
            output = job.value
            connected = logic.is_connected_output(output)
            usb = []
            hardware = None
            if connected and not job.manual and not output.startswith('already'):
                usb = [s for s, state in devices.items() if state == 'device' and connection_type(s) == 'USB'
                       and s not in self.moved_usb
                       and not (s in self.sessions and self.sessions[s].user_closed)
                       and s not in self.closed_serials]
                if usb and not self.adb_failed_since:
                    values = self.read_props(job.address, ['ro.serialno'])
                    if values is None:
                        devices.pop(job.address, None)
                        continue
                    hardware = values[0]
            self.connects.remove(job)
            failures = 0 if connected else self.connect_attempts.get(job.address, (0, 0))[1] + 1
            self.connect_attempts[job.address] = (time.monotonic(), failures)
            if hardware in usb:
                log(f'{job.address} is a device already connected over USB; disconnecting the Wi-Fi connection.')
                self.disconnect(job.address)
                devices.pop(job.address, None)
                self.remove_known_wifi(job.address)
                self.discovery_retry[job.address] = datetime.now() + timedelta(minutes=10)
                continue
            if not job.manual:
                continue
            moving = next((s for s in self.sessions.values() if s.moved_to == 'Wi-Fi'
                           and s.move_address == job.address), None)
            if moving:
                if not connected:
                    self.undo_move(moving, f'adb connect failed ({output})')
                continue
            if connected:
                self.add_scan_port(int(logic.split_address(job.address)[1]))
                self.notify(f'Connected to {job.address}.')
            else:
                self.ui_events.put(('connect_failure', job.address, output))

    def stop_adb_jobs(self):
        for job in self.connects + ([self.discovery] if self.discovery else []):
            job.kill()
        self.connects = []
        self.discovery = None
        self.stop_probe()

    def discovery_disabled(self):
        return self.options.no_discovery or bool(self.serial_filter)

    def update_discovery(self, devices):
        if self.discovery_disabled():
            return
        now = datetime.now()
        if self.discovery:
            output = self.discovery.complete()
            if output is not None:
                self.discovery = None
                for name, address in logic.parse_mdns_services(output):
                    self.scan_found.add(address)
                    if any(name == f'adb-{serial}' for serial in devices):
                        continue
                    self.connect_found(address, name, devices, now)
        if self.probe:
            found = self.probe.complete()
            if found is not None:
                self.probe = None
                for address in found:
                    self.scan_found.add(address)
                    self.connect_found(address, 'port scan', devices, now)
        recent = {address: index for index, address in enumerate(self.known_wifi)}
        for address in sorted(recent, key=lambda a: (a not in self.wifi_seen,
                                                     self.connect_attempts.get(a, (float('-inf'), 0))[0], -recent[a])):
            self.connect_found(address, 'remembered', devices, now)
        if self.discovery or self.probe:
            return
        if self.scanning:
            self.scanning = False
            kinds = [connection_type(s) for s, state in devices.items() if state == 'device']
            self.discovery_status = (f'Last scan {now:%H:%M:%S}: {kinds.count("Wi-Fi")} Wi-Fi, '
                                     f'{kinds.count("USB")} USB')
        if now < self.next_discovery:
            return
        self.next_discovery = now + timedelta(seconds=15)
        self.scan_found.clear()
        try:
            self.discovery = BackgroundCommand([self.tools.adb, 'mdns', 'services'])
        except OSError as error:
            log(f'adb mdns services failed: {error}')
        if self.probe_requested:
            self.probe_requested = False
            try:
                self.start_probe()
            except Exception as error:
                log(f'Wi-Fi port scan failed: {error}')
        if self.discovery or self.probe:
            self.scanning = True
            if self.probe:
                self.discovery_status = 'Scanning for devices...'
        else:
            self.discovery_status = 'Wi-Fi scan: unavailable'

    def connect_found(self, address, source, devices, now):
        if address in self.sessions:
            return
        state = devices.get(address)
        if state and state != 'offline':
            return
        if address in self.discovery_retry and now < self.discovery_retry[address]:
            return
        if any(job.address == address for job in self.connects):
            return
        attempted, failures = self.connect_attempts.get(address, (None, 0))
        if attempted is not None and time.monotonic() - attempted < logic.connect_delay(
                failures, address in self.wifi_seen, source):
            return
        if source == 'remembered' and sum(not job.manual for job in self.connects) >= 4:
            return
        self.connect_attempts[address] = (time.monotonic(), failures)
        if state:
            log(f'Wi-Fi device {address} is offline ({source}); reconnecting.')
            self.disconnect(address, lambda: self.start_connect(address, False))
            devices.pop(address, None)
        else:
            log(f'Found Wi-Fi device {address} ({source}); connecting.')
            self.start_connect(address, False)

    def scan_ports(self):
        return logic.scan_ports(self.saved_scan_ports, self.known_wifi)

    def start_probe(self):
        ports = self.scan_ports()
        hosts = []
        own = set()
        for ip, prefix in local_networks():
            own.add(ip)
            hosts += logic.probe_hosts(ip, prefix)
        targets = []
        for host in dict.fromkeys(hosts):
            if host in own:
                continue
            targets += [f'{host}:{port}' for port in ports]
        targets += [a for a in self.known_wifi if logic.is_ipv4_address(a)]
        targets = list(dict.fromkeys(targets))
        log(f'Scanning {len(targets)} address(es) on port(s) {", ".join(map(str, ports))}.')
        self.probe = Probe(targets)

    def stop_probe(self):
        if self.probe:
            self.probe.stop()
            self.probe = None

    def _read_scan_ports(self):
        ports = []
        for value in read_json(self.paths.scan_ports, []) or []:
            try:
                port = int(str(value))
            except ValueError:
                continue
            if 1 <= port <= 65535 and port not in ports:
                ports.append(port)
        return ports

    def add_scan_port(self, port):
        if port in logic.DEFAULT_SCAN_PORTS or port in self.saved_scan_ports:
            return
        self.saved_scan_ports.append(port)
        log(f'Adding port {port} to the Wi-Fi scan.')
        try:
            write_json(self.paths.scan_ports, self.saved_scan_ports)
        except OSError as error:
            log(f'Could not save {self.paths.scan_ports}: {error}')

    def _read_known_wifi(self):
        result = []
        for value in read_json(self.paths.known_wifi, []) or []:
            if re.match(r'^\S+:\d+$', str(value)) and str(value) not in result:
                result.append(str(value))
        return result

    def update_known_wifi(self, devices):
        for address, state in devices.items():
            if state == 'device' and logic.is_ipv4_address(address) and address not in self.known_wifi:
                self.add_known_wifi(address)

    def add_known_wifi(self, address):
        if not address or address in self.known_wifi:
            return
        self.known_wifi.append(address)
        log(f'Remembering Wi-Fi device {address}.')
        self.save_known_wifi()

    def remove_known_wifi(self, address):
        if address not in self.known_wifi:
            return
        self.known_wifi.remove(address)
        log(f'Forgetting Wi-Fi device {address}.')
        self.save_known_wifi()

    def save_known_wifi(self):
        try:
            write_json(self.paths.known_wifi, self.known_wifi)
        except OSError as error:
            log(f'Could not save {self.paths.known_wifi}: {error}')

    def start_scan(self):
        if self.discovery_disabled() or self.discovery or self.probe:
            return
        self.discovery_retry.clear()
        self.connect_attempts.clear()
        self.next_discovery = datetime.now()
        self.probe_requested = True
        self.discovery_status = 'Scanning for devices...'
        log('Device scan requested.')
        self.request_tick()

    def tick(self):
        if self.exiting:
            return
        self.update_merges()
        self.update_combines()
        self.update_labels()
        self.update_combine_handovers()
        if not self.listing:
            self.start_listing()

    def start_listing(self):
        self.listing = True
        self.list_stale = False
        self.start_job([self.tools.adb, 'devices'], 10, self.complete_listing, include_stderr=True)

    def complete_listing(self, output):
        if self.list_stale and not logic.adb_devices_error(output):
            self.start_listing()
            return
        self.listing = False
        self.update_devices(output)

    def update_devices(self, output):
        now = datetime.now()
        devices = self.get_monitored_devices(output)
        for address in self.disconnecting:
            devices.pop(address, None)
        self.removed_serials.clear()
        self.update_connects(devices)
        self.update_known_wifi(devices)
        self.update_discovery(devices)
        self.update_moves(devices)
        self.update_usb_priority(devices)
        for address, due in list(self.delayed_connects.items()):
            if now < due:
                continue
            del self.delayed_connects[address]
            self.connect_wifi_device(address)
        if self.serial_filter:
            targets = list(self.serial_filter)
        else:
            targets = list(dict.fromkeys(
                [s for s, state in devices.items() if state in ('device', 'unauthorized', 'authorizing')]
                + list(self.sessions)))
        targets = [t for t in targets if not self.test_moved_away(t, devices)]
        for closed_serial in list(self.closed_serials):
            if devices.get(closed_serial) == 'device':
                self.closed_serials[closed_serial] = True
            elif self.closed_serials[closed_serial] and closed_serial not in devices:
                del self.closed_serials[closed_serial]
                log(f'[{closed_serial}] Closed device disconnected; it is shown again when it reconnects.')
        added = [s for s in dict.fromkeys(targets)
                 if s not in self.sessions and s not in self.removed_serials and s not in self.closed_serials]
        for serial in added:
            self.set_state(self.new_session(serial), devices.get(serial, 'missing'))
        if added:
            self.publish()
            self.ui_events.put(('refresh',))
        for serial in targets:
            if serial in self.removed_serials or serial in self.closed_serials:
                continue
            session = self.sessions.get(serial) or self.new_session(serial)
            if session.pending_action and not session.stopping and not self.adb_failed_since:
                self.invoke_pending_action(session)
            if session.user_closed:
                continue
            state = devices.get(serial, 'missing')
            self.set_state(session, state)
            lost_at = session.drop_since or now
            if state == 'device':
                session.missing_since = None
            elif not session.missing_since:
                session.missing_since = lost_at
            if state not in ('missing', 'offline'):
                session.gone_since = None
            elif not session.gone_since:
                session.gone_since = lost_at
            if state != 'device':
                session.booted_at = None
            if serial in self.standby:
                self.stop_power_watch(session)
            else:
                self.update_power_watch(session, state, now)
            if state != 'device' and self.test_device_gone(session, now):
                if session.powering_off:
                    reason = 'was turned off'
                elif session.restarting_at:
                    reason = 'did not come back after restarting'
                else:
                    reason = 'was disconnected'
                log(f'[{serial}] Device {reason}; removed from the list.')
                self.remove_device(session)
                if session.name:
                    self.notify(f'{session.title} {reason} and was removed from the list.')
                continue
            if (session.connector and session.connector.poll() is None
                    and time.monotonic() - session.connector_started >= 20):
                log(f'[{serial}] adb connect did not finish within 20s; retrying.')
                kill_process(session.connector)
                try:
                    session.connector.wait(1)
                except subprocess.TimeoutExpired:
                    pass
            if session.connector and session.connector.poll() is not None:
                session.connector = None
                session.next_connect = now + timedelta(seconds=5)
            if ((state != 'device' or session.drop_since) and not session.connector and re.match(r'^[^\s:]+:\d+$', serial)
                    and now >= session.next_connect):
                if state == 'offline':
                    session.next_connect = now + timedelta(seconds=10)
                    self.disconnect(serial, lambda s=session: self.start_connector(s))
                else:
                    self.start_connector(session)
            if serial in self.standby:
                if not session.name and state == 'device':
                    self.test_device_ready(session, devices)
                active = self.sessions.get(self.standby[serial])
                if session.record_pending and active and active.recording:
                    session.record_pending = False
                    log(f'[{serial}] Recording continues over {connection_type(active.serial)}.')
                if session.display:
                    log(f'[{serial}] Standby: the device is mirrored over '
                        f'{connection_type(self.standby[serial])}.')
                self.stop_display(session)
                continue
            if self.priority_pending and not session.display and not session.recording:
                continue
            if session.record_pending and state == 'device':
                session.record_pending = False
                self.start_recording(session)
                self.join_combine_handover(session)
            ready = [None]
            self.update_display(session, devices, ready)
            if not session.user_closed:
                self.update_recorder(session, devices, ready)
        self.update_device_logs()
        self.update_version_scan()
        self.update_arrange()
        tracked = list(self.sessions.values())
        monitored = [s for s in tracked if not s.disconnected and s.name and s.serial not in self.standby]
        if self.open_windows_requested:
            self.open_windows_requested = False
            reopened = len(self.closed_serials)
            if reopened:
                self.closed_serials.clear()
                self.closed_by_user = False
                self.request_tick()
            if self.has_panel:
                self.ui_events.put(('show_panel',))
            elif not reopened:
                self.notify('scrcpy monitor is already running. Use the tray icon for recording and settings.')
        opened = [s for s in monitored if not s.user_closed]
        if opened:
            self.closed_by_user = False
        if (not self.panel_visible and self.closed_by_user and not opened and not self.screen_active
                and not self.screen_pending
                and not any(s.moved_to for s in tracked) and not self.combine_active() and not self.labels):
            log('All scrcpy windows were closed.')
            self.stop_monitor()

    def start_connector(self, session):
        if self.sessions.get(session.serial) is not session or session.disconnected or session.connector:
            return
        try:
            session.connector = subprocess.Popen(
                [self.tools.adb, 'connect', session.serial], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, **hidden_kwargs())
            session.connector_started = time.monotonic()
        except OSError as error:
            log(f'adb connect {session.serial} failed: {error}')

    def cancel_action(self, session):
        session.pending_action = None
        if session.action:
            session.action.cancel()

    def open_window(self, serials):
        for serial in serials:
            session = self.sessions.get(serial)
            if not session or not session.user_closed:
                continue
            session.user_closed = False
            session.display_failures = 0
            session.next_display_attempt = datetime.now()
            if session.disconnected:
                session.disconnected = False
                self.cancel_action(session)
                session.moved_to = None
                session.gone_since = None
                session.missing_since = None
                session.drop_since = None
                session.restarting_at = None
                session.powering_off = False
                session.next_connect = datetime.now()
                log(f'[{serial}] Reconnecting.')
            else:
                log(f'[{serial}] Reopening scrcpy window.')
        self.request_tick()

    def stop_display(self, session):
        if not session.display:
            return
        display = session.display
        if not display.exited:
            kill_tree(display.pid)
            display.wait(5)
        session.display = None
        if session.window_shown:
            self.request_arrange()
        session.window_shown = False
        session.natural_size = 0

    def close_session(self, session, action):
        session.disconnected = True
        session.user_closed = True
        self.cancel_action(session)
        session.pending_action = action
        session.encoder_search = None
        self.stop_recording(session)
        if not session.moved_to:
            self.stop_device_log([session])
        self.stop_power_watch(session)
        if session.connector:
            if session.connector.poll() is None:
                kill_process(session.connector)
            session.connector = None
        self.stop_display(session)

    def update_usb_priority(self, devices):
        previous = self.standby
        self.standby = {}
        self.priority_pending = False
        if self.serial_filter:
            return
        known = list(dict.fromkeys(list(devices) + list(self.sessions)))
        if not any(connection_type(s) == 'USB' for s in known):
            return
        kept = {}
        for address in [s for s in known if connection_type(s) == 'Wi-Fi']:
            if address not in self.wifi_serials and devices.get(address) == 'device':
                values = self.read_props(address, ['ro.serialno'])
                if values is None:
                    self.priority_pending = True
                    kept.update({s: target for s, target in previous.items() if address in (s, target)})
                    continue
                self.wifi_serials[address] = values[0]
        hidden = set()
        for address in [s for s in known if connection_type(s) == 'Wi-Fi']:
            usb_serial = self.wifi_serials.get(address)
            if not usb_serial or usb_serial in self.moved_usb:
                continue
            if usb_serial in self.closed_serials and address not in self.closed_serials:
                log(f'[{address}] Same device as the closed {usb_serial}; hiding it too.')
                self.closed_serials[address] = False
                if address in self.sessions:
                    self.remove_session(self.sessions[address])
                hidden.add(address)
        standby, handovers = logic.usb_priority(devices, self.sessions, self.wifi_serials, self.moved_usb,
                                                datetime.now(), skip=hidden)
        for address, usb_serial in handovers:
            log(f'[{address}] Missing for 30 seconds; continuing the recording over USB ({usb_serial}).')
            wifi = self.sessions[address]
            if usb_serial in self.sessions and wifi.combine_member:
                wifi.combine_member['open'] += 1
                self.combine_handovers.append({'session': self.sessions[usb_serial], 'member': wifi.combine_member,
                                               'at': datetime.now()})
            self.stop_recording(wifi)
            if usb_serial in self.sessions:
                self.sessions[usb_serial].record_pending = True
        self.standby = {**kept, **standby}

    def invoke_pending_action(self, session):
        action = session.pending_action
        session.pending_action = None
        session.action = Steps(self, self.action_commands(session, action))
        if not self.exiting:
            session.action.advance()

    def finish_action(self, session):
        if session.pending_action:
            self.invoke_pending_action(session)
        session.action.finish()

    def action_commands(self, session, action):
        serial = session.serial
        if action == 'disconnect':
            output = yield ['disconnect', serial]
            log(f'[{serial}] adb disconnect: {output}')
        elif action == 'usb':
            output = yield ['-s', serial, 'usb']
            log(f'[{serial}] adb usb: {output}')
            if 'restarting in USB mode' not in output:
                self.undo_move(session, f'adb usb failed ({output})')
                return
            yield ['disconnect', serial]
            self.remove_known_wifi(serial)
            self.closed_serials.pop(session.move_address, None)
            usb_session = self.sessions.get(session.move_address)
            if usb_session and usb_session.user_closed:
                self.open_window([usb_session.serial])
            session.move_deadline = datetime.now() + timedelta(seconds=30)
        elif action == 'tcpip':
            output = yield ['-s', serial, 'tcpip', '5555']
            log(f'[{serial}] adb tcpip 5555: {output}')
            if 'restarting in TCP mode' not in output:
                self.undo_move(session, f'adb tcpip failed ({output})')
                return
            self.delayed_connects[session.move_address] = datetime.now() + timedelta(seconds=3)
            session.move_deadline = datetime.now() + timedelta(seconds=30)

    def remove_session(self, session):
        self.move_device_log(session)
        self.close_session(session, None)
        self.sessions.pop(session.serial, None)
        self.removed_serials.add(session.serial)

    def remove_device(self, session, user_closed=False):
        serial = session.serial
        partners = []
        if user_closed:
            partners = [s for s, target in self.standby.items() if target == serial]
            if self.standby.get(serial):
                partners.append(self.standby[serial])
            for closed in [serial] + partners:
                self.closed_serials[closed] = False
            self.stop_device_log([session] + [self.sessions[p] for p in partners if p in self.sessions])
        self.remove_session(session)
        for partner in partners:
            if partner in self.sessions:
                self.remove_session(self.sessions[partner])

    def close_device(self, serials):
        sessions = [self.sessions[s] for s in serials if s in self.sessions]
        sessions = [s for s in sessions if not s.moved_to]
        if not sessions:
            return
        affected = list(sessions)
        for session in sessions:
            partners = [s for s, target in self.standby.items() if target == session.serial]
            if self.standby.get(session.serial):
                partners.append(self.standby[session.serial])
            affected += [self.sessions[p] for p in partners if p in self.sessions]

        def run():
            for session in sessions:
                if session.serial not in self.sessions:
                    continue
                log(f'[{session.serial}] Stopped and closed; removed from the list.')
                self.remove_device(session, user_closed=True)
            self.request_tick()

        self.confirm_stop_recording(affected, 'Stop and close', run)

    def refresh(self):
        if self.closed_serials:
            log(f'Refresh: showing closed devices again ({", ".join(self.closed_serials)}).')
            self.closed_serials.clear()
            self.closed_by_user = False
        self.start_scan()
        self.request_tick()

    def stop_power_watch(self, session):
        if not session.power_watch:
            return
        try:
            session.power_watch.kill()
        except OSError:
            pass
        session.power_watch = None

    def update_power_watch(self, session, state, now):
        if session.power_watch:
            if session.power_watch.process.poll() is None:
                return
            output = session.power_watch.complete() or ''
            session.power_watch = None
            session.next_power_watch = now + timedelta(seconds=5)
            result = logic.parse_power_watch(output)
            if result == 'restarting':
                session.restarting_at = now
                log(f'[{session.serial}] Device is restarting ({output}).')
            elif result == 'off':
                session.powering_off = True
                log(f'[{session.serial}] Device is shutting down ({output}).')
        if session.restarting_at and state == 'device' and _seconds(now - session.restarting_at) >= 120:
            session.restarting_at = None
        if (state != 'device' or session.restarting_at or session.powering_off
                or now < session.next_power_watch):
            return
        try:
            session.power_watch = BackgroundCommand([self.tools.adb, '-s', session.serial, 'shell',
                                                     POWER_WATCH_COMMAND])
        except OSError as error:
            session.next_power_watch = now + timedelta(seconds=30)
            log(f'[{session.serial}] Could not watch for restarts: {error}')

    def test_device_gone(self, session, now):
        if self.serial_filter:
            return False
        if session.recording or session.stopping or session.record_pending:
            return False
        if session.powering_off:
            return True
        if self.options.no_discovery and connection_type(session.serial) == 'Wi-Fi':
            return False
        if not session.gone_since:
            return False
        restarting = session.restarting_at
        partner = self.standby.get(session.serial)
        if partner and partner in self.sessions and self.sessions[partner].restarting_at:
            restarting = self.sessions[partner].restarting_at
        if restarting:
            return _seconds(now - restarting) >= 300
        return _seconds(now - session.gone_since) >= 30

    def update_moves(self, devices):
        for session in [s for s in list(self.sessions.values()) if s.moved_to and not s.acting]:
            target = session.move_address
            if devices.get(target) == 'device':
                log(f'[{session.serial}] Switched to {session.moved_to} ({target}).')
                if session.moved_to == 'Wi-Fi':
                    self.moved_usb[session.serial] = target
                    self.add_known_wifi(target)
                self.remove_session(session)
                self.notify(f'{session.title} switched to {session.moved_to} ({target}).')
            elif datetime.now() >= session.move_deadline:
                self.undo_move(session, f'the device did not appear over {session.moved_to} within 30 seconds')

    def undo_move(self, session, reason):
        to = session.moved_to
        target = session.move_address
        log(f'[{session.serial}] Switch to {to} failed: {reason}')
        if to == 'Wi-Fi' and target:
            self.delayed_connects.pop(target, None)
            wifi = self.sessions.get(target)
            if wifi:
                self.remove_session(wifi)
            self.disconnect(target)
        self.open_window([session.serial])
        self.notify(f'Could not switch {session.title} to {to}: {reason}. Restored the {session.connection} '
                    f'connection.', 'warning')

    def test_moved_away(self, serial, devices):
        away, forget = logic.moved_away(serial, devices, self.moved_usb, self.sessions, datetime.now())
        if forget:
            self.moved_usb.pop(serial, None)
        return away

    def confirm_stop_recording(self, sessions, action_text, action):
        if not any(s.recording for s in sessions):
            action()
            return
        titles = ', '.join(s.title for s in sessions)
        self.confirm(f'{action_text} {titles}?\n\nThe recording in progress is stopped and saved.', action)

    def switch_connection(self, serials):
        if self.switching and not self.switching.done:
            return
        self.switching = Steps(self, self.switch_commands(serials))
        self.switching.advance()

    def switch_commands(self, serials):
        sessions = [self.sessions[s] for s in serials if s in self.sessions]
        sessions = [s for s in sessions if not s.disconnected and s.last_state == 'device'
                    and s.connection in ('Wi-Fi', 'USB')]
        kinds = list(dict.fromkeys(s.connection for s in sessions))
        if len(kinds) != 1:
            return
        target = 'USB' if kinds[0] == 'Wi-Fi' else 'Wi-Fi'
        usb_serials = {}
        addresses = {}
        devices = logic.parse_adb_devices((yield ['devices']))
        for session in list(sessions):
            if target == 'USB':
                usb_serial = yield ['-s', session.serial, 'shell', 'getprop', 'ro.serialno']
                if usb_serial and devices.get(usb_serial) == 'device':
                    usb_serials[session.serial] = usb_serial
                    continue
                self.message(f'{session.title} is not connected over USB. Plug in its USB cable (and allow USB '
                             f'debugging) first, then try again.')
                sessions.remove(session)
                continue
            ip = logic.parse_wifi_address((yield ['-s', session.serial, 'shell', 'ip', '-f', 'inet', 'addr', 'show']))
            if ip:
                addresses[session.serial] = f'{ip}:5555'
                continue
            self.message(f'{session.title} is not connected to a Wi-Fi network. Connect it to the same network as '
                         f'this computer and try again.')
            sessions.remove(session)
        sessions = [s for s in sessions if self.sessions.get(s.serial) is s and not s.disconnected]
        if not sessions:
            return
        self.confirm_stop_recording(sessions, f'Switch to {target}',
                                    lambda: self.execute_switch(sessions, target, usb_serials, addresses, devices))

    def execute_switch(self, sessions, target, usb_serials, addresses, devices):
        for session in sessions:
            if session.serial not in self.sessions or session.disconnected:
                continue
            session.moved_to = target
            if target == 'USB':
                usb_serial = usb_serials[session.serial]
                session.move_address = usb_serial
                self.moved_usb.pop(usb_serial, None)
                if self.serial_filter and usb_serial not in self.serial_filter:
                    self.serial_filter.append(usb_serial)
                log(f'[{session.serial}] Switching to USB ({usb_serial}).')
                self.close_session(session, 'usb')
            else:
                usb_serial = session.serial
                standby = next((a for a, u in self.standby.items() if u == usb_serial
                                and connection_type(a) == 'Wi-Fi' and devices.get(a) == 'device'), None)
                if standby:
                    session.move_address = standby
                    log(f'[{usb_serial}] Switching to Wi-Fi ({standby}, already connected).')
                    self.close_session(session, None)
                    session.move_deadline = datetime.now() + timedelta(seconds=30)
                    continue
                session.move_address = addresses[session.serial]
                log(f'[{session.serial}] Switching to Wi-Fi ({session.move_address}).')
                self.close_session(session, 'tcpip')
        self.request_tick()

    def disconnect_device(self, serials):
        sessions = [self.sessions[s] for s in serials if s in self.sessions]
        sessions = [s for s in sessions if s.connection == 'Wi-Fi' and not s.disconnected]
        if not sessions:
            return

        def run():
            for session in sessions:
                log(f'[{session.serial}] Disconnecting.')
                self.close_session(session, 'disconnect')
            self.request_tick()

        self.confirm_stop_recording(sessions, 'Disconnect', run)

    def connect_wifi_device(self, address):
        if not re.search(r':\d+$', address):
            address += ':5555'
        if self.serial_filter and address not in self.serial_filter:
            self.serial_filter.append(address)
        self.closed_serials.pop(address, None)
        session = self.sessions.get(address)
        if session and session.user_closed:
            self.open_window([address])
            return
        log(f'Connecting to {address}.')
        self.start_connect(address, True)
        self.request_tick()

    def toggle_recording(self, serials):
        selected = [self.sessions[s] for s in serials if s in self.sessions and not self.sessions[s].user_closed]
        to_start = [s for s in selected if not s.recording]
        if to_start:
            for session in to_start:
                self.start_recording(session)
        else:
            for session in selected:
                self.stop_recording(session)

    def start_all(self, serials=()):
        for session in self.target_sessions(serials):
            self.start_recording(session)

    def stop_all(self, serials=()):
        for session in self.target_sessions(serials):
            self.stop_recording(session)

    def set_record_dir(self, folder):
        self.record_dir = folder
        self.disk_next_check = 0.0
        log(f'Recordings folder changed to {folder}')

    def set_device_log_dir(self, folder):
        self.device_log_dir = folder
        log(f'Device logs folder changed to {folder} (used by device logs started from now on)')

    def set_log_apps(self, apps):
        self.log_apps = frozenset(apps)
        captures = [s.log_capture for s in self.sessions.values() if s.log_capture]
        captures += [entry[0] for entry in self.log_handovers.values()]
        for capture in captures:
            capture.set_apps(self.log_apps)
        log(f'Apps for per-app logs: {", ".join(sorted(self.log_apps)) or "none"}')

    def scan_running_apps(self, serials):
        running, opened, user_apps = set(), set(), set()
        for serial in serials:
            packages = logic.parse_packages(self.adb(['-s', serial, 'shell', 'pm list packages'], 15))
            user_apps |= logic.parse_packages(self.adb(['-s', serial, 'shell', 'pm list packages -3'], 15))
            user_apps |= {logic.PA_PACKAGE, logic.PIA_PACKAGE} & packages
            text = self.adb(['-s', serial, 'shell', 'ps -A -o PID,NAME'], 10)
            if len(text.split('\n')) <= 3:
                text = self.adb(['-s', serial, 'shell', 'ps'], 10)
            running |= logic.running_apps(text, packages)
            app = logic.foreground_app(self.adb(['-s', serial, 'shell', 'dumpsys window'], 10))
            if app:
                opened.add(app)
        return running | opened, opened, user_apps

    def update_version_scan(self):
        if self.version_scanning or time.monotonic() < self.version_next_scan:
            return
        serials = [s.serial for s in self.sessions.values()
                   if s.last_state == 'device' and s.serial not in self.standby]
        if not serials:
            return
        self.version_scanning = True
        self.version_next_scan = time.monotonic() + 30
        threading.Thread(target=self._scan_versions, args=(serials,), name='version scan', daemon=True).start()

    def _scan_versions(self, serials):
        result = {}
        try:
            for serial in serials:
                if self.exiting:
                    break
                versions = logic.parse_app_versions(self.adb(['-s', serial, 'shell', logic.VERSION_COMMAND], 10))
                if versions is not None:
                    result[serial] = versions
        except Exception as error:
            log(f'Reading PA and PIA versions failed: {error}')
        self.post(lambda: self.complete_version_scan(result))

    def complete_version_scan(self, result):
        self.version_scanning = False
        for serial, versions in result.items():
            text = logic.app_version_text(versions)
            if text != logic.app_version_text(self.app_versions.get(serial)):
                log(f'[{serial}] App versions: {text}')
            self.app_versions[serial] = versions
            session = self.sessions.get(serial)
            if session and session.log_capture:
                session.log_capture.note_versions(versions, False)

    def start_device_log(self, session):
        if (session.log_capture or session.log_starting or session.user_closed
                or session.serial in self.standby):
            return
        session.log_start = Steps(self, self.log_commands(session))
        session.log_start.advance()

    def log_commands(self, session):
        name = session.name
        if not name and session.last_state == 'device':
            name = yield ['-s', session.serial, 'shell', 'getprop', 'ro.product.model']
        hardware = session.serial
        if connection_type(session.serial) == 'Wi-Fi':
            hardware = self.wifi_serials.get(session.serial)
            if not hardware and session.last_state == 'device':
                hardware = yield ['-s', session.serial, 'shell', 'getprop', 'ro.serialno']
                if hardware:
                    self.wifi_serials[session.serial] = hardware
        if session.log_capture or session.user_closed or session.serial in self.standby:
            return
        self.create_device_log(session, safe_name(name or '') or session.safe_serial,
                               safe_name(hardware or '') or session.safe_serial)

    def cancel_log_start(self, session):
        if session.log_start:
            session.log_start.cancel()

    def create_device_log(self, session, device_name, hardware):
        folder = Path(self.device_log_dir) / device_name
        path = logic.device_log_path(str(folder), device_name, hardware, datetime.now(), os.path.exists)
        try:
            capture = LogcatCapture(self.tools.adb, session.serial, path,
                                    f'{device_name}, serial {hardware}, adb {session.serial}', self.tools.env,
                                    self.log_apps)
            capture.start()
        except OSError as error:
            self.notify(f'Could not start device logs for {session.title}: {error}', 'error')
            return
        session.log_capture = capture
        log(f'[{session.serial}] Device logs started: {path}')
        self.notify(f'Device logs started for {session.title}.')

    def complete_device_logs(self, captures, quiet=False):
        captures = [c for c in captures if c]
        for capture in captures:
            capture.request_stop()
        for capture in captures:
            try:
                capture.stop()
                failure = f'; stopped by an error: {capture.error}' if capture.failed else ''
                log(f'Device logs saved: {capture.path} ({capture.entries} entries){failure}')
            except Exception:
                log('ERROR: ' + traceback.format_exc())
        if quiet or not captures:
            return
        if len(captures) == 1:
            self.notify(f'Device logs saved: {captures[0].path}')
        else:
            self.notify(f'Device logs of {len(captures)} devices saved in {self.device_log_dir}')

    def stop_device_log(self, sessions, quiet=False):
        captures = []
        for session in [s for s in sessions if s]:
            self.cancel_log_start(session)
            if session.log_capture:
                captures.append(session.log_capture)
                session.log_capture = None
        self.complete_device_logs(captures, quiet)

    def stop_all_device_logs(self):
        captures = []
        for session in self.sessions.values():
            self.cancel_log_start(session)
            if session.log_capture:
                captures.append(session.log_capture)
                session.log_capture = None
        captures += [entry[0] for entry in self.log_handovers.values()]
        self.log_handovers.clear()
        self.complete_device_logs(captures, True)

    def move_device_log(self, session):
        capture = session.log_capture
        if not capture:
            return
        session.log_capture = None
        serial = session.serial
        moving = bool(session.moved_to and session.move_address)
        candidates = [session.move_address] if moving else []
        if serial in self.standby:
            candidates.append(self.standby[serial])
        candidates += [s for s, target in self.standby.items() if target == serial]
        for candidate in candidates:
            target = self.sessions.get(candidate)
            if (not target or target is session or target.user_closed or target.log_capture
                    or candidate in self.closed_serials):
                continue
            capture.serial = candidate
            target.log_capture = capture
            log(f'[{serial}] Device logs continue over {candidate}.')
            return
        key = session.move_address if moving else serial
        capture.serial = key
        seconds = 60 if session.moved_to else 300
        self.log_handovers[key] = (capture, datetime.now() + timedelta(seconds=seconds))
        log(f'[{serial}] Device logs wait up to {seconds} seconds for {key}.')

    def update_device_logs(self):
        now = datetime.now()
        for key, (capture, until) in list(self.log_handovers.items()):
            session = self.sessions.get(key)
            if session and not session.user_closed and not session.log_capture:
                del self.log_handovers[key]
                session.log_capture = capture
                log(f'[{key}] Device logs resumed.')
            elif now >= until or capture.failed:
                del self.log_handovers[key]
                log(f'[{key}] The device did not come back; saving its device logs.')
                self.complete_device_logs([capture])
        for session in [s for s in list(self.sessions.values()) if s.log_capture]:
            capture = session.log_capture
            if capture.failed:
                session.log_capture = None
                self.complete_device_logs([capture], True)
                self.notify(f'Device logs of {session.title} stopped: {capture.error}. The logs up to that point '
                            f'were saved in {capture.path}.', 'error')
                continue
            if session.serial not in self.standby:
                continue
            active = self.sessions.get(self.standby[session.serial])
            if not active or active.user_closed or active.log_capture:
                continue
            capture.serial = active.serial
            active.log_capture = capture
            session.log_capture = None
            log(f'[{session.serial}] Device logs continue over {active.serial}.')

    def toggle_device_log(self, serials):
        selected = [self.sessions[s] for s in serials if s in self.sessions]
        selected = [s for s in selected if not s.user_closed and s.serial not in self.standby]
        to_start = [s for s in selected if not s.log_capture and not s.log_starting]
        if to_start:
            for session in to_start:
                self.start_device_log(session)
        else:
            self.stop_device_log(selected)

    def start_all_device_logs(self, serials=()):
        for session in self.target_sessions(serials):
            self.start_device_log(session)

    def stop_all_logs(self, serials=()):
        captures = [self.log_handovers.pop(key)[0] for key in list(self.log_handovers) if not serials or key in serials]
        for session in [s for s in self.sessions.values() if not serials or s.serial in serials]:
            self.cancel_log_start(session)
            if session.log_capture:
                captures.append(session.log_capture)
                session.log_capture = None
        self.complete_device_logs(captures)

    def logs_label(self, session):
        capture = session.log_capture
        if not capture:
            return '', None, ''
        started = capture.started_at
        suffix = f' - {logic.format_bytes(capture.size)}'
        if capture.state != 'Logging':
            suffix += ' (waiting for device)'
        return 'Logging ', lambda: _seconds(datetime.now() - started), suffix

    def stop_monitor(self):
        if self.exiting:
            return
        self.exiting = True
        log('Stopping monitor.')
        self.publish()
        steps = [self.stop_adb_jobs]
        steps += [lambda s=s: self.stop_power_watch(s) for s in list(self.sessions.values())]
        steps += [lambda s=s: self.stop_recording(s) for s in list(self.sessions.values())]
        steps.append(self.stop_all_device_logs)
        steps.append(lambda: self.update_stops(20 if self.session_ending else 45))
        steps.append(lambda: self.update_combine_handovers(True))
        steps += [lambda s=s: self.finish_action(s) for s in list(self.sessions.values()) if s.acting]
        steps.append(self.stop_jobs)
        steps += [lambda s=s: self._close_processes(s) for s in list(self.sessions.values())]
        steps.append(lambda: self.update_merges(30 if self.session_ending else 600))
        steps.append(lambda: self.session_ending or self.update_combines(120))
        steps.append(self.stop_combines)
        steps.append(lambda: self.session_ending or self.update_labels(120, force=True))
        steps.append(self.stop_labels)
        for step in steps:
            try:
                step()
            except Exception:
                log('ERROR: ' + traceback.format_exc())
        self.finished.set()

    def _close_processes(self, session):
        if session.connector:
            if session.connector.poll() is None:
                kill_process(session.connector)
            session.connector = None
        if session.display:
            stop_gracefully(session.display.process, 10)
            session.display = None

    def session_status(self, session):
        if session.moved_to:
            return f'Switching to {session.moved_to}...'
        if session.disconnected:
            return 'Disconnected'
        if session.user_closed:
            return 'Window closed'
        if session.powering_off:
            return 'Shutting down' if session.last_state == 'device' else 'Device turned off'
        if session.restarting_at:
            return 'Device restarting'
        if session.serial in self.standby:
            return f'Standby (using {connection_type(self.standby[session.serial])})'
        if session.last_state == 'unauthorized':
            return 'Allow USB debugging on device'
        if session.last_state != 'device':
            return f'Waiting for device ({session.last_state or "missing"})'
        if session.drop_since:
            return 'Reconnecting...'
        if session.display:
            return 'Mirroring' if session.window_shown else 'Waiting for video'
        return 'Opening window'

    def recording_label(self, session):
        if not session.recording:
            return 'Saving...' if session.stopping else '', None, ''
        suffix = ''
        if session.stopping:
            suffix = ' (saving previous)'
        elif not session.recorder:
            suffix = ' (waiting for device)'
        elif len(session.parts) > 1:
            suffix = f' (part {len(session.parts)})'
        if session.combine_member:
            return 'REC combined ', session.combine_member['group']['clock'].elapsed, suffix
        return 'REC ', session.record_clock.elapsed, suffix

    def publish(self):
        views = []
        for session in list(self.sessions.values()):
            views.append(SessionView(
                serial=session.serial, title=session.title, connection=session.connection,
                status=self.session_status(session), recording_label=self.recording_label(session),
                recording=session.recording, user_closed=session.user_closed, disconnected=session.disconnected,
                standby=session.serial in self.standby, last_state=session.last_state, moved_to=session.moved_to,
                stopping=session.stopping, window_shown=bool(session.display and session.window_shown),
                pid=session.display.pid if session.display else 0, logs_label=self.logs_label(session),
                logging=bool(session.log_capture),
                log_path=session.log_capture.path if session.log_capture else ''))
        known = [self.app_versions[s.serial] for s in self.sessions.values()
                 if s.serial in self.app_versions and s.last_state == 'device' and s.serial not in self.standby]
        mismatched = ' and '.join(name for name, package in (('PA', logic.PA_PACKAGE), ('PIA', logic.PIA_PACKAGE))
                                  if logic.version_mismatch(known, package))
        self.snapshot = Snapshot(
            views, discovery_status=self.discovery_status, record_dir=str(self.record_dir),
            device_log_dir=str(self.device_log_dir), log_handovers=len(self.log_handovers), merges=len(self.merges),
            combines=len(self.combines), labels=len(self.labels), combine_active=self.combine_active(),
            connecting=[job.address for job in self.connects if job.manual], exiting=self.exiting,
            scan_enabled=not (self.discovery_disabled() or self.discovery or self.probe),
            refresh_enabled=bool(self.closed_serials) or not (self.discovery_disabled() or self.discovery
                                                              or self.probe),
            scan_ports=self.scan_ports(), discovery_off=self.discovery_disabled(), disk_free=self.disk_free,
            disk_dir=self.disk_checked_dir,
            version_warning=f'{mismatched} version mismatch between devices' if mismatched else '')
