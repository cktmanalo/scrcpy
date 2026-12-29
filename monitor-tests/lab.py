import json
import shutil
import time
import uuid
from pathlib import Path

import psutil

from fake_device import PA, PIA, read_json, write_atomic

FOLDERS = ('bin', 'windows', 'close', 'move', 'connections', 'tcpip', 'woken', 'logcat', 'rpc', 'home', 'tmp',
           'recordings', 'logs')

NAMES = ('python', 'adb', 'scrcpy', 'ffmpeg', 'ffprobe', 'powershell', 'cmd', 'sh', 'logcat')


class Lab:
    def __init__(self, root):
        self.root = Path(root)
        if self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
        for name in FOLDERS:
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.devices = {}
        self.next_pid = 5200
        self.save()

    @property
    def recordings(self):
        return self.root / 'recordings'

    @property
    def logs(self):
        return self.root / 'logs'

    def save(self):
        write_atomic(self.root / 'devices.json', json.dumps(self.devices))

    def add(self, serial, model, usb=True, address=None, tcp=False, mdns=True, size=(270, 480), video=(360, 640),
            apps=(PA, PIA), asleep=False):
        self.next_pid += 100
        self.devices[serial] = {
            'serial': serial, 'model': model, 'usb': usb, 'address': address, 'tcp': tcp, 'mdns': mdns,
            'wifi_on': True, 'window_size': list(size), 'record_size': list(video), 'boot_id': str(uuid.uuid4()),
            'apps': {name: self.next_pid + i for i, name in enumerate(apps)},
            'packages': [PA, PIA, 'com.example.installed', 'com.example.other'], 'foreground': PA,
            'versions': {PA: '5.2.1', PIA: '5.2.1'}, 'asleep': asleep}
        self.save()
        return serial

    def change(self, serial, **values):
        self.devices[serial].update(values)
        self.save()

    def reboot(self, serial):
        old = self.devices[serial]['boot_id']
        pids = {name: pid + 1000 for name, pid in self.devices[serial]['apps'].items()}
        self.change(serial, old_boot_id=old, boot_id=str(uuid.uuid4()), reboot_at=time.time(), apps=pids)

    def power_off(self, serial):
        self.change(serial, off_at=time.time())

    def power_on(self, serial):
        self.change(serial, off_at=None, boot_id=str(uuid.uuid4()))

    def unplug(self, serial):
        self.change(serial, usb=False)

    def plug(self, serial):
        self.change(serial, usb=True)

    def wifi(self, serial, on):
        self.change(serial, wifi_on=on, wifi_off_at=time.time())

    def app(self, serial, package, running):
        apps = dict(self.devices[serial]['apps'])
        if running:
            self.next_pid += 1
            apps[package] = self.next_pid
        else:
            apps.pop(package, None)
        self.change(serial, apps=apps)
        return apps.get(package)

    def windows(self):
        found = []
        for path in (self.root / 'windows').glob('*.json'):
            data = read_json(path)
            if data and psutil.pid_exists(int(path.stem)):
                data['pid'] = int(path.stem)
                found.append(data)
        return sorted(found, key=lambda item: item['title'])

    def window(self, serial):
        return next((w for w in self.windows() if w['serial'] == serial), None)

    def close_window(self, serial):
        (self.root / 'close' / str(self.window(serial)['pid'])).touch()

    def move_window(self, serial, x, y):
        write_atomic(self.root / 'move' / str(self.window(serial)['pid']), json.dumps([x, y]))

    def connect(self, address):
        write_atomic(self.root / 'connections' / address.replace(':', '_'), repr(time.time()))

    def adb_calls(self):
        path = self.root / 'adb.log'
        lines = path.read_text(encoding='utf-8').splitlines() if path.exists() else []
        return [json.loads(line.split(' ', 1)[1]) for line in lines]

    def recorder_calls(self):
        path = self.root / 'scrcpy.log'
        lines = path.read_text(encoding='utf-8').splitlines() if path.exists() else []
        calls = [json.loads(line.split(' ', 1)[1]) for line in lines]
        return [call for call in calls if any(item.startswith('--record=') for item in call)]

    def videos(self, pattern='*.mp4', root=None):
        return sorted(path for path in Path(root or self.recordings).rglob(pattern) if path.is_file())

    def processes(self):
        found = []
        for process in psutil.process_iter(['pid', 'name']):
            if not (process.info['name'] or '').lower().startswith(NAMES):
                continue
            try:
                if process.environ().get('MONITOR_LAB') == str(self.root) \
                        and process.status() != psutil.STATUS_ZOMBIE:
                    found.append(process)
            except (psutil.Error, OSError):
                continue
        return found

    def kill_all(self):
        for process in self.processes():
            try:
                process.kill()
            except psutil.Error:
                pass
