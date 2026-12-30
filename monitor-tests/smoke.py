import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
import zipfile
from pathlib import Path

IS_WINDOWS = sys.platform == 'win32'
IS_MAC = sys.platform == 'darwin'
PLATFORM = 'Windows' if IS_WINDOWS else 'macOS' if IS_MAC else 'Linux'
PACKAGE_CASE = {'Windows': 'REG-52', 'Linux': 'REG-53', 'macOS': 'REG-54'}[PLATFORM]
PANEL_TITLE = re.compile(r'^scrcpy monitor( |$)', re.I)
GUIDE_TITLE = 'Scrcpy Monitor user guide'
CONSOLE_CLASSES = ('ConsoleWindowClass', 'CASCADIA_HOSTING_WINDOW_CLASS')
WM_CLOSE = 0x0010
MESSAGE_TEXT_ID = 0xFFFF
HOME = Path.home()

if IS_WINDOWS:
    LOG_FILE = Path(os.environ['TEMP']) / 'scrcpy-monitor' / 'scrcpy-monitor.log'
elif IS_MAC:
    LOG_FILE = HOME / 'Library/Logs/Scrcpy Monitor/scrcpy-monitor.log'
else:
    LOG_FILE = HOME / '.local/state/scrcpy-monitor/logs/scrcpy-monitor.log'


class CheckFailed(Exception):
    pass


def check(condition, message):
    if not condition:
        raise CheckFailed(message)


def run(*args, timeout=90):
    with tempfile.TemporaryFile() as output:
        code = subprocess.run([str(a) for a in args], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                              timeout=timeout).returncode
        output.seek(0)
        return code, output.read().decode('utf-8', 'replace').strip()


def powershell(script):
    return run('powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', script)


def wait(condition, timeout, what):
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise CheckFailed(f'timed out after {timeout}s waiting for {what}')
        time.sleep(0.5)


def log_text():
    try:
        return LOG_FILE.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def windows_windows():
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(512)
            name = ctypes.create_unicode_buffer(256)
            pid = wintypes.DWORD()
            user32.GetWindowTextW(hwnd, title, 512)
            user32.GetClassNameW(hwnd, name, 256)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append({'id': hwnd, 'title': title.value, 'class': name.value, 'pid': pid.value})
        return True

    user32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(callback), 0)
    return found


def mac_windows():
    import Quartz
    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    found = []
    for item in Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []:
        owner = str(item.get('kCGWindowOwnerName', ''))
        if (PANEL_TITLE.match(owner) or owner == 'scrcpy-monitor') and item.get('kCGWindowLayer', 0) == 0:
            found.append({'id': item.get('kCGWindowNumber'), 'title': str(item.get('kCGWindowName') or 'Scrcpy Monitor'),
                          'class': owner, 'pid': item.get('kCGWindowOwnerPID')})
    return found


def linux_windows():
    code, output = run('xdotool', 'search', '--onlyvisible', '--name', '[Ss]crcpy [Mm]onitor')
    return [{'id': window, 'title': run('xdotool', 'getwindowname', window)[1], 'class': '', 'pid': 0}
            for window in (output.split() if code == 0 else []) if window.isdigit()]


def windows():
    return windows_windows() if IS_WINDOWS else mac_windows() if IS_MAC else linux_windows()


def panels():
    return [w for w in windows() if PANEL_TITLE.match(w['title']) and w['title'] != GUIDE_TITLE]


def processes(names):
    if IS_WINDOWS:
        names = ' or '.join(f"Name='{n}.exe'" for n in names)
        output = powershell(f'Get-CimInstance Win32_Process -Filter "{names}" | ForEach-Object {{ $_.CommandLine }}')[1]
        return [line for line in output.splitlines() if line.strip()]
    output = run('ps', '-axww', '-o', 'args=')[1]
    return [line for line in output.splitlines() if os.path.basename(line.split(' -')[0].strip()) in names]


def close_message(title):
    import ctypes
    user32 = ctypes.windll.user32
    dialog = wait(lambda: next((w for w in windows() if w['title'] == title and w['class'] == '#32770'), None),
                  30, f"the '{title}' message")
    text = ctypes.create_unicode_buffer(1024)
    user32.GetDlgItemTextW(dialog['id'], MESSAGE_TEXT_ID, text, 1024)
    user32.PostMessageW(dialog['id'], WM_CLOSE, 0, 0)
    return text.value


def screenshot(target):
    with contextlib.suppress(Exception):
        if IS_WINDOWS:
            powershell('Add-Type -AssemblyName System.Windows.Forms, System.Drawing; '
                       '$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; '
                       '$i = New-Object System.Drawing.Bitmap $b.Width, $b.Height; '
                       '$g = [System.Drawing.Graphics]::FromImage($i); '
                       '$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); '
                       f"$i.Save('{target}')")
        elif IS_MAC:
            run('screencapture', '-x', target)
        else:
            run('import', '-window', 'root', target)


class WindowsPackage:
    required = ['scrcpy.exe', 'scrcpy-server', 'adb.exe', 'AdbWinApi.dll', 'AdbWinUsbApi.dll', 'ffmpeg.exe',
                'ffprobe.exe', 'SDL3.dll', 'scrcpy-monitor.ps1', 'scrcpy-monitor.vbs', 'scrcpy-monitor-guide.html',
                'scrcpy-monitor-guide.docx', 'README-QA.txt', 'Create Desktop Shortcut.vbs', 'icon.ico', 'update.json']
    tool_commands = [('scrcpy.exe', '--version'), ('adb.exe', 'version'), ('ffmpeg.exe', '-version'),
                     ('ffprobe.exe', '-version')]
    list_args = ['-List']
    show_args = ['-Command', 'ShowPanel']
    exit_args = ['-Command', 'Exit']

    def __init__(self, archive, work):
        with zipfile.ZipFile(archive) as package:
            package.extractall(work)
        self.root = self.tools = next(work.rglob('scrcpy-monitor.ps1')).parent
        self.shortcut = None

    def install(self):
        script = subprocess.Popen(['wscript.exe', str(self.root / 'Create Desktop Shortcut.vbs')])
        message = close_message('scrcpy monitor')
        script.wait(30)
        desktop = powershell("[Environment]::GetFolderPath('Desktop')")[1]
        shortcut = Path(desktop) / 'scrcpy monitor.lnk'
        check(shortcut.is_file(), f'the desktop shortcut was not created in {desktop}')
        self.shortcut = shortcut
        return message or 'desktop shortcut created'

    def cli(self, *args):
        return run('powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                   self.root / 'scrcpy-monitor.ps1', *args)

    def start(self):
        os.startfile(self.shortcut)

    def open_guide(self):
        return False

    def uninstall(self):
        self.shortcut.unlink()

    def kill(self):
        powershell("Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                   "Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '*-File*scrcpy-monitor.ps1*' } | "
                   'ForEach-Object { Stop-Process -Id $_.ProcessId -Force }')


def create_video(tools, source, name):
    with tempfile.TemporaryDirectory() as folder:
        video = Path(folder) / 'video.mp4'
        code, output = run(tools / 'ffmpeg', '-v', 'error', '-f', source, '-i', name, '-t', '2', '-c:v', 'libx264',
                           '-pix_fmt', 'yuv420p', video)
        check(code == 0, f'ffmpeg could not create a video: {output[:300]}')
        code, output = run(tools / 'ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', video)
        check(code == 0 and abs(float(output) - 2) < 0.2, f'the video is not 2 seconds long: {output[:300]}')


class LinuxPackage:
    required = ['scrcpy-monitor', 'install.sh', 'scrcpy-monitor.desktop', 'update.json',
                'scrcpy-monitor-guide-macos-linux.html', 'bin/scrcpy', 'bin/scrcpy-server', 'bin/adb',
                'bin/ffmpeg', 'bin/ffprobe', 'bin/ffmpeg-LICENSE.txt', 'icons/scrcpy.png']
    tool_commands = [('scrcpy', '--version'), ('adb', 'version'), ('ffmpeg', '-version'), ('ffprobe', '-version')]
    list_args = ['--list']
    show_args = ['--command', 'show-panel']
    exit_args = ['--command', 'exit']

    def __init__(self, archive, work):
        with tarfile.open(archive) as package:
            package.extractall(work)
        self.root = work / 'scrcpy-monitor'
        self.tools = self.root / 'bin'
        self.target = HOME / '.local/opt/scrcpy-monitor'
        self.menu_entry = Path(os.environ.get('XDG_DATA_HOME') or HOME / '.local/share') \
            / 'applications/scrcpy-monitor.desktop'

    def install(self):
        code, output = run('sh', self.root / 'install.sh')
        check(code == 0, f'install.sh failed ({code}): {output}')
        check((self.target / 'scrcpy-monitor').is_file(), 'install.sh did not install the application')
        check(self.menu_entry.is_file(), 'install.sh did not create the applications menu entry')
        code, output = run('desktop-file-validate', self.menu_entry)
        check(code == 0, f'the applications menu entry is not valid: {output}')
        return 'install.sh installed the app and its menu entry'

    def ffmpeg(self):
        for name in ('ffmpeg', 'ffprobe'):
            code, output = run('readelf', '-d', self.tools / name)
            outside = [library for library in re.findall(r'NEEDED.*\[(.+)\]', output)
                       if not re.fullmatch(r'(ld-linux-x86-64|lib(c|m|mvec|dl|rt|pthread))\.so\.\d+', library)]
            check(code == 0 and not outside, f'{name} needs libraries that must be installed: {outside or output[:300]}')
        create_video(self.tools, 'x11grab', os.environ['DISPLAY'])
        return 'needs nothing installed and records the screen as an H.264 video'

    def cli(self, *args):
        return run(self.target / 'scrcpy-monitor', *args)

    def start(self):
        result = subprocess.run(['gio', 'launch', str(self.menu_entry)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        check(result.returncode == 0, f'starting from the menu entry failed ({result.returncode})')

    def open_guide(self):
        run('xdotool', 'windowactivate', '--sync', panels()[0]['id'])
        run('xdotool', 'key', '--clearmodifiers', 'alt+h')
        time.sleep(1)
        run('xdotool', 'key', 'Return')
        return True

    def uninstall(self):
        code, output = run('sh', self.target / 'install.sh', '--uninstall')
        check(code == 0 and not self.menu_entry.exists() and not self.target.exists(),
              f'install.sh --uninstall left files behind: {output}')

    def kill(self):
        run('pkill', '-9', '-f', 'opt/scrcpy-monitor/scrcpy-monitor')


class MacPackage:
    required = ['Contents/MacOS/scrcpy-monitor', 'Contents/Info.plist', 'Contents/Resources/bin/ffmpeg',
                'Contents/Resources/bin/ffprobe', 'Contents/Resources/bin/ffmpeg-LICENSE.txt']
    tool_commands = LinuxPackage.tool_commands
    list_args = LinuxPackage.list_args
    show_args = LinuxPackage.show_args
    exit_args = LinuxPackage.exit_args

    def __init__(self, archive, work):
        code, output = run('ditto', '-x', '-k', archive, work)
        check(code == 0, f'the package could not be extracted: {output}')
        self.root = work / 'Scrcpy Monitor.app'
        self.tools = next(self.root.rglob('scrcpy-server')).parent
        self.target = HOME / 'Applications' / self.root.name

    def install(self):
        shutil.rmtree(self.target, ignore_errors=True)
        self.target.parent.mkdir(exist_ok=True)
        code, output = run('ditto', self.root, self.target)
        check(code == 0, f'copying the app failed: {output}')
        check(any(self.target.rglob('scrcpy-monitor-guide-macos-linux.html')), 'the user guide is not in the app')
        return 'app copied to the Applications folder'

    def ffmpeg(self):
        for name in ('ffmpeg', 'ffprobe'):
            code, output = run('otool', '-L', self.tools / name)
            outside = [line.split()[0] for line in output.splitlines()[1:]
                       if not line.strip().startswith(('/usr/lib/', '/System/Library/'))]
            check(code == 0 and not outside, f'{name} needs libraries that are not part of macOS: {outside or output}')
            minimum = re.search(r'\bminos (\d+)', run('otool', '-l', self.tools / name)[1])
            check(minimum and int(minimum[1]) <= 11, f'{name} does not run on macOS 11')
        code, output = run(self.tools / 'ffmpeg', '-hide_banner', '-f', 'avfoundation', '-list_devices', 'true', '-i', '')
        check('Capture screen 0' in output, f'ffmpeg cannot record the screen: {output[:300]}')
        create_video(self.tools, 'lavfi', 'testsrc=duration=2:size=1280x720:rate=30')
        return 'needs nothing installed, finds the screen and creates an H.264 video'

    def cli(self, *args):
        return run(self.target / 'Contents/MacOS/scrcpy-monitor', *args)

    def start(self):
        code, output = run('open', self.target)
        check(code == 0, f'opening the app failed ({code}): {output}')

    def open_guide(self):
        process = f'(first process whose unix id is {panels()[0]["pid"]})'
        code, output = run('osascript', '-e', f'''
            tell application "System Events"
                set frontmost of {process} to true
                delay 1
                tell {process}
                    click menu item "User guide" of menu 1 of menu bar item "Help" of menu bar 1
                end tell
            end tell''')
        check(code == 0, f'Help > User guide could not be clicked: {output}')
        return True

    def uninstall(self):
        shutil.rmtree(self.target)

    def kill(self):
        run('pkill', '-9', '-f', 'MacOS/scrcpy-monitor')


class Smoke:
    def __init__(self, package, output):
        self.package = package
        self.output = output
        self.steps = []

    def step(self, name, action):
        started = time.monotonic()
        try:
            note, ok = str(action() or 'OK'), True
        except Exception as error:
            note, ok = str(error) or type(error).__name__, False
            if not isinstance(error, CheckFailed):
                traceback.print_exc()
            screenshot(self.output / (re.sub(r'\W+', '-', name.lower()) + '-failed.png'))
        print(f'{"PASS" if ok else "FAIL"}  {name} ({time.monotonic() - started:.1f}s): {note}', flush=True)
        self.steps.append({'name': name, 'ok': ok, 'note': note})
        return ok

    def contents(self):
        missing = [name for name in self.package.required if not (self.package.root / name).exists()]
        check(not missing, 'missing from the package: ' + ', '.join(missing))
        return f'{len(self.package.required)} expected files found'

    def tool_versions(self):
        found = []
        for name, option in self.package.tool_commands:
            code, output = run(self.package.tools / name, option)
            check(code == 0 and output, f'{name} {option} failed ({code}): {output[:300]}')
            found.append(output.splitlines()[0])
        return '; '.join(found)

    def list_devices(self):
        code, output = self.package.cli(*self.package.list_args)
        check(code == 0 and 'No devices found.' in output, f'unexpected output ({code}): {output[:300]}')
        check('Monitor started' not in log_text(), 'the monitor was started')
        return 'No devices found.'

    def not_running(self):
        code, output = self.package.cli(*self.package.exit_args)
        check(code == 1 and 'not running' in output, f'unexpected output ({code}): {output[:300]}')
        return output

    def start(self):
        started = time.monotonic()
        self.package.start()
        wait(panels, 90, 'the control panel to open by itself')
        opened = time.monotonic() - started
        wait(lambda: 'Monitor started (' in log_text(), 90, 'the monitor to start')
        time.sleep(5)
        consoles = [w['title'] for w in windows() if w['class'] in CONSOLE_CLASSES
                    and re.search('powershell|scrcpy', w['title'], re.I)]
        check(not consoles, f'a console window is visible: {consoles}')
        check('ffmpeg not found' not in log_text(), 'the monitor did not find its ffmpeg')
        return f'control panel opened by itself in {opened:.1f} s, without a console window'

    def show_panel(self):
        code, output = self.package.cli(*self.package.show_args)
        check(code == 0, f'the show panel command failed ({code}): {output[:300]}')
        found = wait(panels, 60, 'the control panel window')
        screenshot(self.output / 'control-panel.png')
        return f"control panel opened: '{found[0]['title']}'"

    def guide(self):
        before = len(windows())
        if not self.package.open_guide():
            return 'the guide is in the package; opening it from Help is checked by SAN-07'
        wait(lambda: any(w['title'] == GUIDE_TITLE for w in windows()) or IS_MAC and len(windows()) > before,
             30, 'the user guide window')
        time.sleep(1)
        screenshot(self.output / 'user-guide.png')
        return 'user guide opened from Help'

    def exit(self):
        code, output = self.package.cli(*self.package.exit_args)
        check(code == 0, f'the exit command failed ({code}): {output[:300]}')
        wait(lambda: 'Monitor stopped.' in log_text(), 90, 'the monitor to stop')
        wait(lambda: not panels(), 30, 'the control panel to close')
        wait(lambda: not processes(['scrcpy', 'ffmpeg', 'scrcpy-monitor']), 30, 'the monitor processes to end')
        errors = [line for line in log_text().splitlines() if re.search('ERROR|Traceback', line)]
        check(not errors, 'errors in the log: ' + ' / '.join(errors[:3]))
        return 'monitor stopped, no processes left, no errors in the log'

    def main(self):
        self.step('Package contents', self.contents)
        self.step('Bundled tools', self.tool_versions)
        if not IS_WINDOWS:
            self.step('Bundled ffmpeg', self.package.ffmpeg)
        if self.step('Install', self.package.install):
            self.step('List devices', self.list_devices)
            self.step('Command without a running monitor', self.not_running)
            if self.step('Start', self.start):
                if self.step('Show control panel', self.show_panel):
                    self.step('Open user guide', self.guide)
                self.step('Exit', self.exit)
            self.package.kill()
            self.step('Uninstall', self.package.uninstall)
        with contextlib.suppress(Exception):
            run(self.package.tools / self.package.tool_commands[1][0], 'kill-server')

    def results(self):
        by_name = {s['name']: s for s in self.steps}
        launch = [by_name.get(name, {'name': name, 'ok': False, 'note': 'not reached'})
                  for name in ('Start', 'Show control panel')]
        failed = [s for s in self.steps if not s['ok']]
        return [
            {'id': 'SAN-01', 'result': 'Pass' if all(s['ok'] for s in launch) else 'Fail',
             'note': 'Packaged build: ' + '; '.join(s['note'] for s in launch)},
            {'id': PACKAGE_CASE, 'result': 'Fail' if failed else 'Pass',
             'note': 'Packaged build: ' + ('; '.join(f"{s['name']}: {s['note']}" for s in failed) if failed
                                           else f'{len(self.steps)} smoke checks passed')}]


def main():
    parser = argparse.ArgumentParser(description='Smoke test of a packaged scrcpy monitor')
    parser.add_argument('archive')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    work = output.parent / 'smoke package'
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    LOG_FILE.unlink(missing_ok=True)

    kind = WindowsPackage if IS_WINDOWS else MacPackage if IS_MAC else LinuxPackage
    smoke = Smoke(kind(Path(args.archive).resolve(), work), output)
    smoke.main()
    (output / 'results.json').write_text(
        json.dumps({'platform': PLATFORM, 'suite': 'smoke', 'results': smoke.results(), 'steps': smoke.steps},
                   indent=1), encoding='utf-8')
    if LOG_FILE.is_file():
        shutil.copyfile(LOG_FILE, output / 'scrcpy-monitor.log')
    failed = sum(not s['ok'] for s in smoke.steps)
    print(f'\n{len(smoke.steps) - failed} of {len(smoke.steps)} smoke checks passed on {PLATFORM}.')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
