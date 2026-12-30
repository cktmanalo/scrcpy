import contextlib
import ctypes
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

IS_WINDOWS = sys.platform == 'win32'
IS_MAC = sys.platform == 'darwin'
PLATFORM = 'Windows' if IS_WINDOWS else 'macOS' if IS_MAC else 'Linux'
HERE = Path(__file__).resolve().parent
REPLY_TIMEOUT = 30
GUIDE = 'scrcpy-monitor-guide.html' if IS_WINDOWS else 'scrcpy-monitor-guide-macos-linux.html'
READY_LINE = '$script:ClocksReady = $true'
FAULT = re.compile(r'\bERROR\b|Traceback|Exception\b')
WM_CLOSE = 0x0010


class CaseFailed(Exception):
    pass


def tool(name):
    found = os.environ.get('LAB_' + name.upper()) or shutil.which(name)
    if not found:
        raise SystemExit(f'{name} is needed to run the monitor tests')
    return str(found)


def run(*args, timeout=120, **kwargs):
    with tempfile.TemporaryFile() as output:
        code = subprocess.run([str(a) for a in args], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                              timeout=timeout, **kwargs).returncode
        output.seek(0)
        return code, output.read().decode('utf-8', 'replace').strip()


def flag(name):
    return '-' + ''.join(part.capitalize() for part in name.split('-')) if IS_WINDOWS else '--' + name


def command_name(name):
    return ''.join(part.capitalize() for part in name.split('-')) if IS_WINDOWS else name


def build_stage(source, target, version, fakes=None):
    source, target = Path(source), Path(target)
    shutil.rmtree(target, ignore_errors=True)
    if IS_WINDOWS:
        shutil.copytree(fakes, target)
        for name in ('scrcpy-monitor.ps1', 'scrcpy-monitor.vbs', GUIDE):
            shutil.copyfile(source / name, target / name)
        shutil.copyfile(source / 'app/data/icon.ico', target / 'icon.ico')
        script = target / 'scrcpy-monitor.ps1'
        text = script.read_bytes().decode('utf-8-sig')
        if text.count(READY_LINE) != 1:
            raise SystemExit('The place to add the test bridge to the Windows monitor was not found exactly once')
        text = text.replace(READY_LINE, f". '{HERE / 'bridge.ps1'}'\r\n{READY_LINE}")
        text = text.replace('New-Object System.Windows.Forms.FolderBrowserDialog', 'New-LabFolderDialog')
        script.write_bytes(b'\xef\xbb\xbf' + text.encode('utf-8'))
        (target / 'scrcpy-server').write_bytes(b'server')
    else:
        shutil.copytree(source / 'monitor-py', target, ignore=shutil.ignore_patterns('__pycache__', 'tests'))
        shutil.copyfile(source / GUIDE, target / GUIDE)
        (target / 'icons').mkdir()
        for name in ('scrcpy.png', 'disconnected.png'):
            shutil.copyfile(source / 'app/data' / name, target / 'icons' / name)
    (target / 'update.json').write_text(json.dumps(
        {'Repo': 'example/monitor-tests', 'Version': version, 'Built': '2020-01-01T00:00:00Z'}), encoding='utf-8')
    return target


class Monitor:
    def __init__(self, lab, stage, options=None, expired=lambda: False):
        self.lab = lab
        self.stage = Path(stage)
        self.options = options or {}
        self.expired = expired
        self.process = None
        self.request = 0
        self.slowest = (0.0, '')
        self.started_at = 0.0
        self.exit_code = None
        home = lab.root / 'home'
        if IS_WINDOWS:
            self.data = home / 'scrcpy-monitor'
            self.log_file = lab.root / 'tmp/scrcpy-monitor/scrcpy-monitor.log'
        elif IS_MAC:
            self.data = home / 'Library/Application Support/Scrcpy Monitor'
            self.log_file = home / 'Library/Logs/Scrcpy Monitor/scrcpy-monitor.log'
        else:
            self.data = home / '.local/share/scrcpy-monitor'
            self.log_file = home / '.local/state/scrcpy-monitor/logs/scrcpy-monitor.log'
        self.settings_file = self.data / 'settings.json'
        self.wifi_file = self.data / 'wifi-devices.json'
        self.output = lab.root / 'monitor-output.txt'
        if not IS_WINDOWS:
            self.write_tools()

    def write_tools(self):
        for name in ('adb', 'scrcpy'):
            path = self.lab.root / 'bin' / name
            path.write_text(f'#!/bin/sh\nexec "{sys.executable}" -c '
                            f'\'import sys; sys.path.insert(0, "{HERE}"); import fake_device; '
                            f'fake_device.main("{name}")\' "$@"\n', encoding='utf-8')
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        (self.lab.root / 'bin/scrcpy-server').write_bytes(b'server')

    def seed(self, **settings):
        self.data.mkdir(parents=True, exist_ok=True)
        values = {'RecordDir': str(self.lab.recordings), 'DeviceLogDir': str(self.lab.logs), 'AutoUpdateCheck': False}
        values.update(settings)
        self.settings_file.write_text(json.dumps({k: v for k, v in values.items() if v is not None}), encoding='utf-8')

    def settings(self):
        try:
            return json.loads(self.settings_file.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            return {}

    def env(self):
        root = self.lab.root
        env = dict(os.environ, MONITOR_LAB=str(root), MONITOR_STAGE=str(self.stage),
                   MONITOR_OPTIONS=json.dumps(self.options), LAB_FFMPEG=tool('ffmpeg'), PYTHONDONTWRITEBYTECODE='1')
        for name in ('ADB', 'SCRCPY', 'FFMPEG', 'FFPROBE'):
            env.pop(name, None)
        if IS_WINDOWS:
            env.update(LOCALAPPDATA=str(root / 'home'), TEMP=str(root / 'tmp'), TMP=str(root / 'tmp'))
            if self.options.get('no_ffmpeg'):
                blocked = {str(Path(tool(name)).parent).lower() for name in ('ffmpeg', 'ffprobe')}
                env['PATH'] = os.pathsep.join(p for p in env['PATH'].split(os.pathsep)
                                              if p.strip('"').rstrip('\\').lower() not in blocked
                                              and not (Path(p.strip('"')) / 'ffmpeg.exe').exists())
        else:
            env.update(HOME=str(root / 'home'), XDG_DATA_HOME=str(root / 'home/.local/share'),
                       XDG_STATE_HOME=str(root / 'home/.local/state'), TMPDIR=str(root / 'tmp'),
                       SCRCPY=str(root / 'bin/scrcpy'), ADB=str(root / 'bin/adb'), FFMPEG=tool('ffmpeg'),
                       FFPROBE=tool('ffprobe'), SCRCPY_SERVER_PATH=str(root / 'bin/scrcpy-server'))
        env.update(self.options.get('env') or {})
        return {k: v for k, v in env.items() if v is not None}

    def program(self):
        if IS_WINDOWS:
            return ['powershell.exe', '-NoProfile', '-Sta', '-ExecutionPolicy', 'Bypass', '-File',
                    str(self.stage / 'scrcpy-monitor.ps1')]
        return [sys.executable, str(HERE / 'bridge_qt.py')]

    @staticmethod
    def arguments(options):
        result = []
        for name, value in options.items():
            name = flag(name.replace('_', '-'))
            if value is True:
                result.append(name)
            elif value not in (None, False):
                result += [name, str(value)]
        return result

    def start(self, wait_ready=True, **options):
        if self.expired():
            raise CaseFailed('the monitor was not started again')
        if not self.settings_file.exists():
            self.seed()
        for path in (self.lab.root / 'rpc').glob('*'):
            path.unlink()
        self.request = 0
        self.exit_code = None
        self.started_at = time.time()
        self.log_start = self.log_size()
        flags = {}
        if IS_WINDOWS:
            flags['creationflags'] = subprocess.CREATE_NO_WINDOW
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
        with open(self.output, 'ab') as output:
            self.process = subprocess.Popen(self.program() + self.arguments(options), env=self.env(), stdout=output,
                                            stderr=output, stdin=subprocess.DEVNULL, cwd=self.lab.root, **flags)
        if wait_ready:
            self.wait_log('Monitor started (', 60)
            self.state()
        return self

    def cli(self, *args, timeout=60):
        return run(*self.program(), *args, env=self.env(), cwd=self.lab.root, timeout=timeout)

    def command(self, name, serial=None):
        args = [flag('command'), command_name(name)] + ([flag('serial'), serial] if serial else [])
        code, output = self.cli(*args)
        if code:
            raise CaseFailed(f'the {name} command failed ({code}): {output[-300:]}')
        return output

    def running(self):
        if self.process is None:
            return False
        self.exit_code = self.process.poll()
        return self.exit_code is None

    def call(self, op, timeout=REPLY_TIMEOUT, **args):
        self.request += 1
        folder = self.lab.root / 'rpc'
        temporary = folder / f'req-{self.request}.tmp'
        temporary.write_text(json.dumps(dict(args, op=op)), encoding='utf-8')
        started = time.monotonic()
        for attempt in range(20):
            try:
                temporary.replace(folder / f'req-{self.request}.json')
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)
        response = folder / f'res-{self.request}.json'
        while not response.exists():
            if not self.running():
                raise CaseFailed(f'the monitor ended (exit code {self.exit_code}) while asked to {op}: '
                                 f'{self.output_tail()}')
            if time.monotonic() - started > timeout:
                raise CaseFailed(f'the monitor is stuck: no answer to "{op}" for {timeout} s')
            time.sleep(0.02)
        elapsed = time.monotonic() - started
        if elapsed > self.slowest[0]:
            self.slowest = (elapsed, op)
        for _ in range(50):
            try:
                reply = json.loads(response.read_text(encoding='utf-8-sig'))
                break
            except (OSError, ValueError):
                time.sleep(0.02)
        else:
            raise CaseFailed(f'the answer to "{op}" could not be read')
        if not reply['ok']:
            raise CaseFailed(f'{op} {json.dumps(args)}: {reply["error"]}')
        return reply.get('value')

    def state(self):
        return self.call('state')

    def output_tail(self):
        with contextlib.suppress(OSError):
            return self.output.read_text(encoding='utf-8', errors='replace')[-800:].strip()
        return ''

    def wait(self, condition, timeout, what):
        deadline = time.monotonic() + timeout
        while True:
            state = self.state()
            if condition(state):
                return state
            if time.monotonic() >= deadline:
                rows = '; '.join(' | '.join(str(r[k]) for k in ('title', 'connection', 'status', 'recording', 'logs'))
                                 for r in state['rows']) or 'no devices'
                dialog = f"; open message: {state['dialog']['text'][:200]}" if state.get('dialog') else ''
                raise CaseFailed(f"timed out after {timeout} s waiting for {what}. List: {rows}. "
                                 f"Status bar: {state['status_bar']}{dialog}")
            time.sleep(0.2)

    def wait_for(self, condition, timeout, what):
        deadline = time.monotonic() + timeout
        while True:
            value = condition()
            if value:
                return value
            if time.monotonic() >= deadline:
                raise CaseFailed(f'timed out after {timeout} s waiting for {what}')
            time.sleep(0.2)

    def log_size(self):
        try:
            return self.log_file.stat().st_size
        except OSError:
            return 0

    def log(self, start=0):
        try:
            with open(self.log_file, 'rb') as handle:
                handle.seek(start)
                return handle.read().decode('utf-8', 'replace')
        except OSError:
            return ''

    def wait_log(self, text, timeout, start=None, count=1):
        start = self.log_start if start is None else start

        def found():
            content = self.log(start)
            hits = content.count(text) if isinstance(text, str) else len(text.findall(content))
            if hits >= count:
                return content
            if not self.running() and self.exit_code is not None:
                content = self.log(start)
                if (content.count(text) if isinstance(text, str) else len(text.findall(content))) >= count:
                    return content
                raise CaseFailed(f'the monitor ended (exit code {self.exit_code}) before "{text}" was logged: '
                                 f'{self.output_tail()}')
            return None

        name = text if isinstance(text, str) else text.pattern
        times = f' {count} times' if count > 1 else ''
        return self.wait_for(found, timeout, f'the log line "{name}"{times}')

    def faults(self, start=0, output=False):
        found = [line.strip() for line in self.log(start).splitlines() if FAULT.search(line)]
        if output:
            with contextlib.suppress(OSError):
                text = self.output.read_text(encoding='utf-8', errors='replace')
                position = text.find('Traceback')
                if position >= 0:
                    found.append(' '.join(text[position:].split())[-300:])
        return found

    def row(self, serial, state=None):
        return next((r for r in (state or self.state())['rows'] if r['serial'] == serial), None)

    def session(self, serial, state=None):
        return next((s for s in (state or self.state())['sessions'] if s['serial'] == serial), None)

    def mirrored(self, *serials, timeout=60):
        def ready(state):
            rows = {r['serial']: r['status'] for r in state['rows']}
            sessions = {s['serial']: s['shown'] for s in state['sessions']}
            return all(sessions.get(s) and (not state['panel'] or rows.get(s, 'Mirroring') == 'Mirroring')
                       and self.lab.window(s) for s in serials)
        return self.wait(ready, timeout, f'{", ".join(serials)} to be mirrored')

    def gone(self, serial, timeout=60):
        return self.wait(lambda s: not self.session(serial, s) and not self.row(serial, s)
                         and not self.lab.window(serial), timeout, f'{serial} to be removed from the list')

    def select(self, *serials):
        self.call('select', serials=list(serials))
        chosen = {r['serial'] for r in self.state()['rows'] if r['selected']}
        if chosen != set(serials):
            raise CaseFailed(f'selected {sorted(serials)} but {sorted(chosen)} are selected in the list')

    def click(self, button, *serials):
        if serials:
            self.select(*serials)
        self.call('click', button=button)

    def menu(self, item):
        self.wait(lambda s: s['menu'].get(item, {'enabled': True})['enabled'], 5, f'"{item}" to be enabled')
        self.call('menu', item=item)

    def tray(self, item, device=None):
        self.call('tray', item=item, device=device)

    def dialog(self, timeout=20, contains=''):
        return self.wait(lambda s: s['dialog'] and contains.lower() in (s['dialog']['text'] + s['dialog']['title'])
                         .lower(), timeout, f'a message{" with " + repr(contains) if contains else ""}')['dialog']

    def answer(self, button, **args):
        self.call('answer', button=button, **args)

    def quiet(self, timeout=90):
        return self.wait(lambda s: not s['busy'], timeout, 'the recordings to be finished')

    def recording(self, *serials, timeout=40, text='REC'):
        def ready(state):
            sessions = {s['serial']: s['recording'] for s in state['sessions']}
            rows = {r['serial']: r['recording'] for r in state['rows']}
            return all(sessions.get(s) and (not state['panel'] or rows.get(s, '').startswith(text)) for s in serials)
        state = self.wait(ready, timeout, f'{", ".join(serials)} to show {text}')
        self.wait_for(lambda: len(self.recorders()) >= len(serials), 40, 'the recorders to start')
        return state

    def recorders(self):
        found = []
        for process in self.lab.processes():
            with contextlib.suppress(psutil.Error):
                if any(a.startswith('--record=') for a in process.cmdline()):
                    found.append(process)
        return found

    def record(self, *serials, seconds=8, button='toggle'):
        self.click(button, *serials)
        self.recording(*serials)
        time.sleep(seconds)

    def stop_recording(self, *serials, timeout=120):
        start = self.log_size()
        self.click('toggle', *serials)
        self.wait_log('Recording saved', timeout, start, len(serials))
        self.quiet()
        return start

    def wait_exit(self, timeout=120):
        try:
            self.exit_code = self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            raise CaseFailed(f'the monitor did not end within {timeout} s. Last log lines: '
                             + ' / '.join(self.log().splitlines()[-4:])) from None
        if self.exit_code:
            raise CaseFailed(f'the monitor ended with exit code {self.exit_code}: {self.output_tail()}')
        if 'Monitor stopped.' not in self.log(self.log_start):
            raise CaseFailed('the monitor ended without its normal "Monitor stopped." line')
        self.no_processes()

    def no_processes(self, timeout=20):
        def left():
            return [p for p in self.lab.processes() if p.pid != os.getpid()]
        deadline = time.monotonic() + timeout
        while left() and time.monotonic() < deadline:
            time.sleep(0.3)
        names = []
        for process in left():
            with contextlib.suppress(psutil.Error):
                names.append(' '.join(process.cmdline())[-160:])
        if names:
            raise CaseFailed('processes are left after the monitor ended: ' + ' / '.join(names[:4]))

    def exit(self, timeout=120):
        self.menu('Exit')
        self.wait_exit(timeout)

    def close_x(self):
        if IS_WINDOWS:
            handle = self.call('panel_handle')
            ctypes.windll.user32.PostMessageW(ctypes.c_void_p(handle), WM_CLOSE, 0, 0)
        else:
            self.call('close_panel')

    def terminate(self):
        if IS_WINDOWS:
            raise CaseFailed('not available on Windows')
        self.process.send_signal(signal.SIGTERM)

    def close(self):
        if self.process and self.running():
            with contextlib.suppress(Exception):
                self.process.kill()
                self.process.wait(20)
        self.lab.kill_all()


def screenshot(target):
    with contextlib.suppress(Exception):
        if IS_WINDOWS:
            from PIL import ImageGrab
            ImageGrab.grab(all_screens=True).save(target)
        elif IS_MAC:
            run('screencapture', '-x', target, timeout=20)
        else:
            run('import', '-window', 'root', target, timeout=20)
