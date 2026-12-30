import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

if sys.platform == 'win32':
    import msvcrt

LAB = Path(os.environ.get('MONITOR_LAB') or '.')
SHUTDOWN_SECONDS = 2.0
BOOT_SECONDS = 12.0
CONNECT_TIMEOUT = 1.0
PA = 'com.global.wwca'
PIA = 'com.global.integrated'
GROUP = {'creationflags': 0x00000200} if sys.platform == 'win32' else {'start_new_session': True}


def retry(action, default=None):
    for _ in range(40):
        try:
            return action()
        except FileNotFoundError:
            return default
        except (PermissionError, ValueError):
            time.sleep(0.025)
    return default


def write_atomic(path, text):
    temporary = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    temporary.write_text(text, encoding='utf-8')
    for _ in range(80):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            time.sleep(0.025)
    temporary.unlink(missing_ok=True)


def read_json(path, default=None):
    return retry(lambda: json.loads(path.read_text(encoding='utf-8')), default)


def file_name(text):
    return re.sub(r'[^A-Za-z0-9_.-]', '_', text)


def say(text=''):
    sys.stdout.write(text + '\n')
    sys.stdout.flush()


class Device:
    def __init__(self, data):
        self.data = data
        self.serial = data['serial']
        self.address = data.get('address')

    def phase(self, now=None):
        now = now or time.time()
        off, reboot = self.data.get('off_at'), self.data.get('reboot_at')
        if off:
            return 'stopping' if now < off + SHUTDOWN_SECONDS else 'off'
        if reboot:
            if now < reboot + SHUTDOWN_SECONDS:
                return 'restarting'
            if now < reboot + BOOT_SECONDS:
                return 'off'
        return 'on'

    def booted_at(self):
        reboot = self.data.get('reboot_at')
        return reboot + BOOT_SECONDS if reboot else 0

    @property
    def boot(self):
        return self.data.get('old_boot_id') if self.phase() == 'restarting' else self.data['boot_id']

    def tcp_enabled(self):
        return bool(self.data.get('tcp')) or (LAB / 'tcpip' / file_name(self.serial)).exists()

    def reachable(self):
        return bool(self.address) and self.data.get('wifi_on', True) and self.tcp_enabled() and self.phase() != 'off'

    def transports(self):
        found = {}
        if self.data.get('usb') and self.phase() != 'off':
            found[self.serial] = 'device'
        if self.address:
            connected = retry(lambda: float((LAB / 'connections' / file_name(self.address)).read_text()), 0.0)
            booted = self.booted_at()
            alive = connected and (connected >= booted or time.time() < self.data.get('reboot_at', 0) + SHUTDOWN_SECONDS)
            if alive and self.tcp_enabled() and self.phase() != 'off':
                if self.data.get('wifi_on', True):
                    found[self.address] = 'device'
                elif time.time() < self.data.get('wifi_off_at', 0) + 4:
                    found[self.address] = 'offline'
        return found


def devices():
    data = read_json(LAB / 'devices.json', {}) or {}
    return [Device(item) for item in data.values()]


def find(serial):
    for device in devices():
        state = device.transports().get(serial)
        if state:
            return device, state
    return None, None


@contextmanager
def write_lock(name):
    if sys.platform != 'win32':
        yield
        return
    with open(LAB / f'{name}.lock', 'a') as lock:
        for _ in range(200):
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.01)
        yield


def note(name, text):
    with write_lock(name), open(LAB / name, 'a', encoding='utf-8') as log:
        log.write(f'{time.time():.3f} {text}\n')


def connect(address):
    device = next((d for d in devices() if d.address == address), None)
    if device and device.reachable():
        if address in device.transports():
            say(f'already connected to {address}')
            return 0
        write_atomic(LAB / 'connections' / file_name(address), repr(time.time()))
        say(f'connected to {address}')
        return 0
    time.sleep(CONNECT_TIMEOUT)
    say(f"failed to connect to '{address}': Connection timed out")
    return 1


def disconnect(address):
    path = LAB / 'connections' / file_name(address)
    if path.exists():
        retry(path.unlink)
        say(f'disconnected {address}')
        return 0
    say(f"error: no such device '{address}'")
    return 1


def running_apps(device):
    apps = device.data.get('apps', {})
    if device.phase() == 'on' and time.time() < device.booted_at() + 1:
        return {}
    return {name: int(pid) for name, pid in apps.items() if pid}


def getprop(device, name):
    values = {
        'sys.boot_completed': '1' if time.time() >= device.booted_at() + 1 else '',
        'ro.product.model': device.data['model'],
        'ro.serialno': device.serial,
        'ro.build.version.sdk': '30',
        'ro.build.version.release': '11'}
    return values.get(name, '')


def shell(device, serial, command):
    if command.startswith('while [ -z $(getprop sys.shutdown.requested)'):
        while True:
            current, state = find(serial)
            if not current or state != 'device':
                return 1
            phase = current.phase()
            if phase == 'restarting':
                say('1reboot/reboot')
                return 0
            if phase == 'stopping':
                say('0userrequested/shutdown,userrequested')
                return 0
            time.sleep(0.25)
    if 'KEYCODE_POWER' in command or 'KEYCODE_WAKEUP' in command:
        write_atomic(LAB / 'woken' / file_name(device.serial), command)
        return 0
    if command.startswith('if [ "$(getprop sys.boot_completed)" = 1 ]'):
        if getprop(device, 'sys.boot_completed'):
            versions = device.data.get('versions', {})
            for package in (PA, PIA):
                say('@' + package)
                say(f'    versionName={versions[package]}' if package in versions else f'Unable to find package: {package}')
        return 0
    match = re.match(r'getprop (\S+)$', command)
    if match:
        say(getprop(device, match.group(1)))
        return 0
    if command.startswith('date '):
        say(datetime.now().strftime('%m-%d %H:%M:%S'))
        return 0
    if command == 'cat /proc/sys/kernel/random/boot_id':
        say(device.boot)
        return 0
    if command == 'ps' or command.startswith('ps -A'):
        say('  PID NAME')
        for pid, name in ((1, 'init'), (180, 'zygote'), (402, 'system_server'), (610, 'com.android.systemui')):
            say(f'{pid:>5} {name}')
        for name, pid in running_apps(device).items():
            say(f'{pid:>5} {name}')
        return 0
    if command.startswith('pm list packages'):
        for name in device.data.get('packages', []):
            say('package:' + name)
        if '-3' not in command:
            say('package:com.android.systemui')
        return 0
    if command.startswith('dumpsys window'):
        name = device.data.get('foreground') or 'com.android.launcher3'
        say(f'  mCurrentFocus=Window{{4d1f2a3 u0 {name}/{name}.MainActivity}}')
        return 0
    if command.startswith('dumpsys power'):
        say('  mWakefulness=' + ('Asleep' if device.data.get('asleep') else 'Awake'))
        return 0
    if command.startswith('ip -f inet addr show'):
        say('1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536')
        say('    inet 127.0.0.1/8 scope host lo')
        if device.address and device.data.get('wifi_on', True):
            say('8: wlan0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500')
            say(f'    inet {device.address.split(":")[0]}/24 brd 10.77.0.255 scope global wlan0')
        return 0
    note('unknown.log', f'shell {command}')
    return 0


def logcat(serial):
    device, state = find(serial)
    if state != 'device':
        return 1
    buffer = LAB / 'logcat' / f'{file_name(device.serial)}-{device.boot}.log'
    count = 0
    if buffer.exists():
        text = buffer.read_text(encoding='utf-8')
        count = text.count('[ ')
        sys.stdout.write(text)
        sys.stdout.flush()
    known = running_apps(device)
    ticks = 0
    with open(buffer, 'a', encoding='utf-8') as history:

        def entry(pid, tag, text, level='I'):
            nonlocal count
            count += 1
            now = datetime.now()
            block = (f'[ {now:%m-%d %H:%M:%S}.{now.microsecond // 1000:03d} {pid:>5}:{pid:>5} {level}/{tag} ]\n'
                     f'{text}\n\n')
            history.write(block)
            history.flush()
            sys.stdout.write(block)

        while True:
            device, state = find(serial)
            if state != 'device':
                return 1
            apps = running_apps(device)
            for name, pid in known.items():
                if apps.get(name) != pid:
                    entry(402, 'ActivityManager', f'Killing {pid}:{name}/u0a101 (adj 0): stop {name} due to from pid 4021')
                    entry(402, 'ActivityManager', f'Process {name} (pid {pid}) has died: fg TOP')
            for name, pid in apps.items():
                if known.get(name) != pid:
                    entry(402, 'ActivityManager', f'Start proc {pid}:{name}/u0a101 for activity {{{name}/.MainActivity}}')
            known = apps
            ticks += 1
            entry(402, 'SystemServer', f'device entry {count}')
            for name, pid in apps.items():
                entry(pid, 'AppLog', f'{name} entry {count}')
            sys.stdout.flush()
            time.sleep(0.4)


def adb(args):
    note('adb.log', json.dumps(args))
    broken = LAB / 'adb-broken'
    if broken.exists():
        delay = retry(lambda: float(broken.read_text() or 0), 0)
        time.sleep(delay or 0)
        sys.stderr.write('error: cannot connect to daemon\n')
        return 1
    serial = None
    if args[:1] == ['-s']:
        serial, args = args[1], args[2:]
    command = args[0] if args else ''
    if command in ('start-server', 'kill-server'):
        return 0
    if command == 'version':
        say('Android Debug Bridge version 1.0.41')
        return 0
    if command == 'devices':
        say('List of devices attached')
        for device in devices():
            for name, state in device.transports().items():
                say(f'{name}\t{state}')
        say()
        return 0
    if command == 'connect':
        return connect(args[1])
    if command == 'disconnect':
        return disconnect(args[1])
    if command == 'mdns':
        say('List of discovered mdns services')
        for device in devices():
            if device.data.get('mdns') and device.reachable():
                say(f'adb-{device.serial}-Ab12\t_adb._tcp\t{device.address}')
        return 0
    if command == 'forward':
        return 0
    device, state = find(serial)
    if not device:
        sys.stderr.write(f"adb: device '{serial}' not found\n")
        return 1
    if state != 'device':
        sys.stderr.write('adb: device offline\n')
        return 1
    if command == 'get-state':
        say('device')
        return 0
    if command == 'tcpip':
        write_atomic(LAB / 'tcpip' / file_name(device.serial), args[1])
        say(f'restarting in TCP mode port: {args[1]}')
        return 0
    if command == 'usb':
        retry((LAB / 'tcpip' / file_name(device.serial)).unlink)
        say('restarting in USB mode')
        return 0
    if command == 'logcat':
        return logcat(serial)
    if command == 'shell':
        hung = LAB / 'shell-hung'
        if hung.exists() and hung.read_text() == device.serial:
            time.sleep(30)
        return shell(device, serial, ' '.join(args[1:]))
    note('unknown.log', ' '.join(args))
    return 0


def option(args, name):
    for argument in args:
        if argument.startswith(name + '='):
            return argument[len(name) + 1:]
    return None


def encode(width, height, *output, **kwargs):
    return subprocess.Popen(
        [os.environ['LAB_FFMPEG'], '-v', 'error', '-y', '-re', '-f', 'lavfi', '-i',
         f'testsrc=size={width}x{height}:rate=10', '-t', '900', '-c:v', 'libx264', '-preset', 'ultrafast',
         '-pix_fmt', 'yuv420p', *output], stdin=subprocess.PIPE, **GROUP, **kwargs)


def finish(encoder):
    if encoder.poll() is not None:
        return
    try:
        encoder.stdin.write(b'q')
        encoder.stdin.flush()
    except OSError:
        pass
    encoder.wait(15)


def record(args, serial):
    device, state = find(serial)
    if state != 'device':
        say(f'ERROR: Could not find ADB device {serial}')
        return 1
    if device.data.get('encoder_busy') and not option(args, '--video-encoder'):
        say('ERROR: Encoding error: android.media.MediaCodec$CodecException: Error 0xfffffff4')
        return 1
    width, height = device.data['record_size']
    target = option(args, '--record')
    boot = device.boot
    stopping = []
    for name in ('SIGINT', 'SIGTERM', 'SIGBREAK', 'SIGHUP'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stopping.append(True))
    rotated = device.data.get('rotated')
    muxer = None
    if rotated is None:
        encoder = encode(width, height, target)
    else:
        muxer = subprocess.Popen([os.environ['LAB_FFMPEG'], '-v', 'error', '-y', '-f', 'h264', '-framerate', '10', '-i',
                                  'pipe:0', '-c', 'copy', target], stdin=subprocess.PIPE, **GROUP)
        encoder = encode(width, height, '-f', 'h264', '-flush_packets', '1', 'pipe:1', stdout=muxer.stdin)
    say('INFO: Recording started to mp4 file: ' + target)
    lost = False
    while not stopping and encoder.poll() is None:
        device, state = find(serial)
        if state != 'device' or device.boot != boot or device.phase() == 'off':
            lost = True
            say('WARN: Device disconnected')
            break
        if muxer and device.data.get('rotated') != rotated:
            rotated = device.data.get('rotated')
            finish(encoder)
            size = (height, width) if rotated else (width, height)
            encoder = encode(*size, '-f', 'h264', '-flush_packets', '1', 'pipe:1', stdout=muxer.stdin)
        time.sleep(0.15)
    finish(encoder)
    if muxer:
        muxer.stdin.close()
        muxer.wait(15)
    say('INFO: Recording complete to mp4 file: ' + target)
    return 2 if lost else 0


def display(args, serial):
    from PySide6.QtCore import QRect, Qt, QTimer
    from PySide6.QtGui import QColor, QPainter
    from PySide6.QtWidgets import QApplication, QWidget

    device, state = find(serial)
    if state != 'device':
        say(f'ERROR: Could not find ADB device {serial}')
        return 1
    title = option(args, '--window-title') or device.data['model']
    control = option(args, '--record-control')
    report = LAB / 'windows' / f'{os.getpid()}.json'
    close = LAB / 'close' / str(os.getpid())
    move = LAB / 'move' / str(os.getpid())
    app = QApplication(sys.argv[:1])
    if sys.platform == 'darwin':
        app.focusWindowChanged.disconnect()

    class Screen(QWidget):
        shown = False
        recording = False

        def paintEvent(self, _):
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor('#202a38'))
            painter.setPen(QColor('white'))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, title + ('\n\nREC' if self.recording else ''))
            painter.fillRect(QRect(0, 0, self.width(), 6), QColor('#c62828' if self.recording else '#2e7d32'))

        def closeEvent(self, event):
            event.accept()
            app.exit(0)

        def tick(self):
            if close.exists():
                retry(close.unlink)
                self.close()
                return
            position = read_json(move)
            if position:
                retry(move.unlink)
                self.move(*position)
            current, state = find(serial)
            if not self.shown:
                asleep = current and current.data.get('asleep')
                woken = retry((LAB / 'woken' / file_name(device.serial)).read_text, '')
                if state != 'device' or asleep and 'KEYCODE_POWER' not in woken:
                    return
                self.shown = True
                self.show()
                say('INFO: Renderer: software')
                say('INFO: Texture: %dx%d' % tuple(device.data['record_size']))
            recording = bool(control) and retry(Path(control).read_text, '').strip() == '1'
            if recording != self.recording:
                self.recording = recording
                self.update()
            frame, inner = self.frameGeometry(), self.geometry()
            text = json.dumps({
                'serial': serial, 'title': title, 'recording': recording, 'visible': self.isVisible(),
                'frame': [frame.x(), frame.y(), frame.width(), frame.height()],
                'client': [inner.x(), inner.y(), inner.width(), inner.height()]})
            if text != self.reported:
                self.reported = text
                write_atomic(report, text)

    screen = Screen()
    screen.reported = ''
    screen.setWindowTitle(title)
    screen.resize(*device.data['window_size'])
    for name in ('SIGINT', 'SIGTERM', 'SIGBREAK', 'SIGHUP'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: app.exit(0))
    timer = QTimer()
    timer.timeout.connect(screen.tick)
    timer.start(200)
    say(f'INFO: ADB device found: {serial}')
    try:
        return app.exec()
    finally:
        report.unlink(missing_ok=True)


def scrcpy(args):
    if '--version' in args:
        say('scrcpy 3.3.4 <https://github.com/Genymobile/scrcpy>')
        return 0
    note('scrcpy.log', json.dumps(args))
    if '--list-encoders' in args:
        device, _ = find(args[args.index('-s') + 1])
        if not device or device.data.get('encoders_unlisted'):
            return 1
        say('[server] INFO: List of video encoders:')
        say("    --video-codec=h264 --video-encoder=OMX.google.h264.encoder    (sw)")
        return 0
    serial = args[args.index('-s') + 1]
    if option(args, '--record'):
        return record(args, serial)
    return display(args, serial)


def main(role=None):
    role = role or Path(sys.argv[0]).stem.lower()
    sys.stdout.reconfigure(encoding='utf-8', newline='\n')
    try:
        code = scrcpy(sys.argv[1:]) if role == 'scrcpy' else adb(sys.argv[1:])
        sys.stdout.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        code = 1
    except OSError as error:
        if role == 'scrcpy':
            raise
        note('unknown.log', f'{sys.argv[1:]}: {error}')
        code = 1
    os._exit(code)


if __name__ == '__main__':
    main()
