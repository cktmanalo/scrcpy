import contextlib
import json
import os
import re
import shutil
import struct
import subprocess
import time
from pathlib import Path

import psutil

from fake_device import PA, PIA
from monitor import IS_MAC, IS_WINDOWS, PLATFORM, CaseFailed, run, tool

P630 = 'SIM-P630'
T650 = '10.77.0.12:5555'
V660 = '10.77.0.13:5555'
P630_WIFI = '10.77.0.11:5555'
LEFTOVERS = re.compile(r'_labeling|_part\d+|\.combining|_joining')
LOG_ENTRY = re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}\s+\d+-\d+\s+\S.*\s[VDIWEFA]\s\s')
MARKER = re.compile(r'^-{20,} .+ \(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\) -{20,}$')
SCENARIOS = []


def scenario(suite, *ids, only=(), tray=True, limit=420):
    def add(function):
        if not only or PLATFORM in only:
            SCENARIOS.append({'suite': suite, 'ids': ids, 'function': function, 'tray': tray, 'limit': limit})
        return function
    return add


def add_p630(lab, **values):
    return lab.add(P630, 'P630', **dict({'size': (240, 360), 'video': (320, 480)}, **values))


def add_t650(lab, **values):
    lab.add('SIM-T650P', 'T650p', **dict({'usb': False, 'address': T650, 'tcp': True}, **values))
    return T650


def add_v660(lab, **values):
    lab.add('SIM-V660P', 'V660p', **dict({'usb': False, 'address': V660, 'tcp': True}, **values))
    return V660


def owner(lab, serial):
    return next(name for name, d in lab.devices.items() if serial in (name, d['address']))


def video_info(path):
    code, text = run(tool('ffprobe'), '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                     'stream=width,height:format=duration', '-of', 'json', path)
    if code:
        raise CaseFailed(f'{Path(path).name} does not open: {text[-300:]}')
    data = json.loads(text)
    code, errors = run(tool('ffmpeg'), '-v', 'error', '-xerror', '-i', path, '-fps_mode', 'vfr', '-f', 'null', '-')
    if code or errors:
        raise CaseFailed(f'{Path(path).name} does not play to the end: {errors[-300:]}')
    stream = data['streams'][0]
    return stream['width'], stream['height'], float(data['format']['duration'])


def frame(path, at=1.0):
    width, height, _ = video_info(path)
    pixels = subprocess.run([tool('ffmpeg'), '-v', 'error', '-ss', str(at), '-i', str(path), '-frames:v', '1', '-f',
                             'rawvideo', '-pix_fmt', 'gray', '-'], stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=60).stdout
    if len(pixels) != width * height:
        raise CaseFailed(f'no picture could be read from {Path(path).name}')
    return width, height, pixels


def runs(flags, minimum=8, gap=3):
    found, start, last = [], None, None
    for index, value in enumerate(flags):
        if value:
            if start is None:
                start = index
            last = index
        elif start is not None and index - last > gap:
            if last - start + 1 >= minimum:
                found.append((start, last + 1))
            start = None
    if start is not None and last - start + 1 >= minimum:
        found.append((start, last + 1))
    return found


def check_header(path, width=320, height=480):
    got_width, got_height, duration = video_info(path)
    header = got_height - height
    if got_width != width or not 12 <= header <= height // 12:
        raise CaseFailed(f'{Path(path).name} is {got_width}x{got_height}; expected the {width}x{height} screen with one '
                         'device name header above it')
    _, _, pixels = frame(path, min(1.0, duration / 2))
    strip = pixels[:got_width * header]
    if max(strip) - min(strip) < 60:
        raise CaseFailed(f'the header of {Path(path).name} has no readable device name')
    return duration


def check_folder(lab, expected, root=None):
    files = lab.videos(root=root)
    names = [f.name for f in files]
    left = [str(f.relative_to(root or lab.recordings)) for f in Path(root or lab.recordings).rglob('*')
            if f.is_file() and LEFTOVERS.search(f.name)]
    if left:
        raise CaseFailed(f'temporary files are left: {", ".join(left)}')
    if len(files) != expected:
        raise CaseFailed(f'expected {expected} video(s) but found {len(files)}: {", ".join(names) or "none"}')
    return files


def file_of(lab, model, root=None):
    files = [f for f in lab.videos(root=root) if f.parent.name == model]
    if len(files) != 1:
        raise CaseFailed(f'expected one recording for {model} but found {len(files)}')
    return files[0]


def combined_of(lab):
    files = [f for f in lab.videos() if f.parent.name == 'Combined']
    if len(files) != 1:
        raise CaseFailed(f'expected one combined video but found {len(files)}')
    return files[0]


def combined_screens(path):
    width, height, pixels = frame(path)
    count = {}
    for value in pixels[:width * 4]:
        count[value] = count.get(value, 0) + 1
    background = max(count, key=count.get)
    different = [abs(p - background) > 14 for p in pixels]
    columns = [sum(different[x + y * width] for y in range(0, height, 2)) > height // 40 for x in range(width)]
    screens = []
    for left, right in runs(columns, 40):
        rows = [sum(different[y * width + left:y * width + right]) > (right - left) * 0.1 for y in range(height)]
        blocks = runs(rows, 40, 40)
        if len(blocks) != 1:
            raise CaseFailed(f'the combined video has {len(blocks)} picture(s) in columns {left}-{right}')
        top, bottom = blocks[0]
        name_bar = pixels[(top + 2) * width + left + 4]
        while top < bottom and abs(pixels[(top + 2) * width + left + 4] - name_bar) < 10:
            top += 1
        top += 2
        screens.append((left, top, right - left, bottom - top))
    return screens


def overlaps(windows):
    for index, a in enumerate(windows):
        for b in windows[index + 1:]:
            ax, ay, aw, ah = a['frame']
            bx, by, bw, bh = b['frame']
            if ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah:
                return f"{a['title']} and {b['title']}"
    return None


def outside(windows, area):
    x, y, w, h = area
    return [win['title'] for win in windows
            if win['frame'][0] < x - 9 or win['frame'][1] < y - 9
            or win['frame'][0] + win['frame'][2] > x + w + 9 or win['frame'][1] + win['frame'][3] > y + h + 9]


def confirm(m, text=''):
    dialog = m.dialog(contains=text)
    m.answer('Yes' if 'Yes' in dialog['buttons'] else 'OK')
    m.wait(lambda s: not s['dialog'], 10, 'the message to close')
    return dialog


def acknowledge(m, text):
    dialog = m.dialog(contains=text)
    m.answer('OK')
    m.wait(lambda s: not s['dialog'], 10, 'the message to close')
    return dialog


def idle_scan(m):
    return m.wait(lambda s: s['buttons']['refresh']['enabled'], 60, 'the device scan to finish')


def left_mirroring(m, serial, timeout=30):
    return m.wait(lambda s: (m.row(serial, s) or {}).get('status') != 'Mirroring', timeout,
                  f'{serial} to stop mirroring')


def watch_restart(m, serial, timeout=90):
    statuses = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = m.row(serial)
        if row is None:
            raise CaseFailed(f'{serial} was removed from the list during the restart; states: {statuses}')
        if not statuses or statuses[-1] != row['status']:
            statuses.append(row['status'])
        if 'Device restarting' in statuses and row['status'] == 'Mirroring':
            return statuses
        time.sleep(0.2)
    raise CaseFailed(f'{serial} did not go through a restart back to mirroring; states: {statuses}')


def release(tag='qa-v99.0.0-1-gabcdef01', body='New things', published='2099-01-01T00:00:00Z'):
    import platform as host
    machine = host.machine().lower()
    if IS_WINDOWS:
        name = f'scrcpy-monitor-portable-{tag}.zip'
    elif IS_MAC:
        name = f"scrcpy-monitor-macos-{'arm64' if machine == 'arm64' else 'x86_64'}-{tag}.zip"
    else:
        name = f"scrcpy-monitor-linux-{ {'amd64': 'x86_64', 'arm64': 'aarch64'}.get(machine, machine)}-{tag}.tar.gz"
    page = f'https://github.com/example/monitor-tests/releases/tag/{tag}'
    return {'tag_name': tag, 'html_url': page, 'body': body, 'published_at': published,
            'assets': [{'name': name, 'browser_download_url': f'{page}/{name}'}]}


def shown_version(tag):
    match = re.fullmatch(r'(?:qa-)?v?(\d+(?:\.\d+)+)(?:-(\d+)-g[0-9a-f]+)?', tag)
    if not match:
        return tag.removeprefix('qa-')
    parts = [int(part) for part in match.group(1).split('.')]
    build = int(match.group(2) or 0)
    if len(parts) == 4:
        parts[3] += build
    else:
        parts += [0] * (3 - len(parts)) + [build]
    return '.'.join(map(str, parts))


@scenario('sanity', 'SAN-01', 'SAN-02', 'SAN-03', 'SAN-04', 'SAN-07', 'SAN-08')
def launch(t):
    lab = t.lab()
    m = t.monitor(lab)
    with t.case('SAN-01') as c:
        c.step('Start the monitor without a device')
        m.start()
        state = m.wait(lambda s: s['panel'] and s['panel']['visible'], 15, 'the control panel')
        c.note(f'opened in {time.time() - m.started_at:.1f} s')
        c.expect(not state['rows'], 'the list is not empty')
        m.exit()
        add_p630(lab), add_t650(lab), add_v660(lab)
        c.step('Start the monitor')
        m.start()
        state = m.wait(lambda s: s['panel'] and s['panel']['visible'], 15, 'the control panel')
        m.wait(lambda s: s['rows'], 30, 'the connected device in the list')
        c.note(f'device listed after {time.time() - m.started_at:.1f} s')
        c.expect(state['panel']['title'].startswith('Scrcpy Monitor'), f"title is {state['panel']['title']}")
        c.expect(state['panel']['title'].split()[-1].lstrip('v') == shown_version(t.version),
                 f"title {state['panel']['title']} does not show version {shown_version(t.version)}")
        c.expect(state['tray'] and state['tray']['visible'] or not t.has_tray, 'there is no tray icon')
        c.note(state['panel']['title'])
    with t.case('SAN-02') as c:
        c.step('Wait for the USB device')
        state = m.mirrored(P630)
        c.expect(m.row(P630, state)['connection'] == 'USB', 'the device is not listed as USB')
        c.expect('P630' in lab.window(P630)['title'], 'the mirroring window has no device name')
    with t.case('SAN-03') as c:
        c.step('Wait for the Wi-Fi scan')
        state = m.mirrored(T650, V660)
        c.expect(m.row(T650, state)['connection'] == 'Wi-Fi', 'the device is not listed as Wi-Fi')
        idle_scan(m)
    with t.case('SAN-04') as c:
        c.step('Three devices, then Window > Arrange windows')
        state = m.mirrored(P630, T650, V660)
        c.expect(len(state['rows']) == 3, f"{len(state['rows'])} rows instead of 3")
        c.expect(len(lab.windows()) == 3, f'{len(lab.windows())} windows instead of 3')
        arrange(t, m, c)
    with t.case('SAN-07') as c:
        c.step('Help > User guide')
        m.menu('User guide')
        guide = m.wait(lambda s: s['guide'], 30, 'the user guide')['guide']
        c.expect(('macos-linux' in guide['file']) != IS_WINDOWS, f"the guide {guide['file']} is not for {PLATFORM}")
        c.expect(guide['length'] > 5000, 'the guide has no content')
        m.call('close_dialogs')
    with t.case('SAN-08') as c:
        c.step('Help > About')
        m.menu('About')
        about = m.wait(lambda s: s['about'], 30, 'the About window')['about']
        text = about['text'].lower()
        c.expect('screen record' in text or 'record' in text and 'screen' in text, 'the screen recorder is missing')
        c.expect('log' in text, 'device logs are missing')
        c.expect('control panel opens' in text and 'ffmpeg' in text, 'the start or the included tools are missing')
        version = m.state()['panel']['title'].split()[-1].lstrip('v')
        c.expect(version in about['text'], f'version {version} is missing')
        m.call('close_dialogs')
    with t.case('SAN-03') as c:
        c.step('Restart; the remembered device must return without being announced')
        m.exit()
        lab.change('SIM-T650P', mdns=False)
        for path in (lab.root / 'connections').glob('*'):
            path.unlink()
        m.start()
        m.mirrored(T650)
        m.exit()


def arrange(t, m, c):
    start = m.log_size()
    lab = m.lab
    for window in lab.windows():
        lab.move_window(window['serial'], 40, 60)
    m.wait_for(lambda: overlaps(lab.windows()), 15, 'the windows to be stacked for the test')
    m.menu('Arrange windows')
    found = m.wait_for(lambda: next((x for x in (f'Arranged {len(lab.windows())} device window(s).',
                                                 'Cannot arrange device windows') if x in m.log(start)), None), 30,
                       'the windows to be arranged')
    if found.startswith('Cannot'):
        if m.state()['dialog']:
            acknowledge(m, 'Cannot arrange')
        c.expect(IS_MAC, 'windows cannot be arranged: ' + m.log(start)[-300:])
        c.note('Arranging needs the Accessibility permission, which this macOS runner does not have; '
               'the message was checked instead')
        return False
    m.wait_for(lambda: not overlaps(lab.windows()), 15, 'the windows to stop overlapping')
    area = m.state()['screen']
    c.expect(not outside(lab.windows(), area), f'windows are off the screen: {outside(lab.windows(), area)}')
    return True


@scenario('sanity', 'SAN-05', 'SAN-06')
def recordings(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('SAN-05') as c:
        c.step('Record for 30 s')
        m.record(P630, seconds=30)
        c.expect(lab.window(P630)['recording'], 'the window does not show that it records')
        c.expect(re.match(r'REC \d\d:\d\d:\d\d', m.row(P630)['recording']), 'the list does not show the recording time')
        m.stop_recording(P630)
        duration = check_header(check_folder(lab, 1)[0])
        c.expect(29 <= duration <= 45, f'the video lasts {duration:.1f} s instead of about 30 s')
        c.note(f'{duration:.1f} s')
    with t.case('SAN-06') as c:
        c.step('Record combined for 30 s')
        shutil.rmtree(lab.recordings / 'P630', ignore_errors=True)
        combined(m, c, 30, P630, T650)
        check_folder(lab, 3)
        check_header(file_of(lab, 'P630'))
        check_header(file_of(lab, 'T650p'), 360, 640)
        c.expect(len(combined_screens(combined_of(lab))) == 2, 'the combined video does not show two screens')
        c.expect(re.fullmatch(r'Screen_Recording_Combined_\d{8}_\d{6}\.mp4', combined_of(lab).name),
                 f'unexpected name {combined_of(lab).name}')


def combined(m, c, seconds, *serials):
    m.click('combine', *serials)
    m.recording(*serials, text='REC combined')
    time.sleep(seconds)
    start = m.log_size()
    m.click('toggle', *serials)
    log = m.wait_log('Recording saved:', 180, start, len(serials))
    m.quiet(180)
    c.expect('Combined recording saved' in log, 'the combined video was not saved: ' + log[-400:])
    return log


@scenario('sanity', 'SAN-09')
def exit_recording(t):
    leave_while_recording(t, 'SAN-09', 'File > Exit while recording', lambda m: m.menu('Exit'))


@scenario('sanity', 'SAN-10')
def close_recording(t):
    leave_while_recording(t, 'SAN-10', 'Close the control panel while recording', lambda m: m.close_x())


def leave_while_recording(t, name, step, leave):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case(name) as c:
        c.step(step)
        m.record(P630)
        leave(m)
        m.wait_exit()
        c.expect(not lab.windows(), 'mirroring windows are left')
        duration = check_header(check_folder(lab, 1)[0])
        c.expect(duration > 6, f'the video lasts only {duration:.1f} s')
        errors = m.log(m.log_start).split('Stopping monitor', 1)[-1]
        c.expect('did not stop gracefully' not in errors, 'a process had to be killed')


@scenario('regression', 'REG-01', 'REG-02', 'REG-30')
def restart_device(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-01') as c:
        c.step('Restart the device')
        lab.reboot(P630)
        c.note(' > '.join(watch_restart(m, P630)))
        m.mirrored(P630, T650)
        c.expect(sum(w['serial'] == P630 for w in lab.windows()) == 1, 'the device has more than one window')
    with t.case('REG-02', 'REG-30') as c:
        c.step('Restart the device while recording')
        time.sleep(6)
        m.record(P630, seconds=7)
        lab.reboot(P630)
        watch_restart(m, P630)
        m.recording(P630, timeout=60, text='REC')
        m.wait(lambda s: '(part 2)' in m.row(P630, s)['recording'], 60, 'the second part of the recording')
        time.sleep(8)
        start = m.stop_recording(P630)
        log = m.log(start)
        duration = check_header(check_folder(lab, 1)[0])
        c.expect(duration > 13, f'the video lasts {duration:.1f} s, so one of the two parts is missing')
        c.expect(log.count('Adding the device name header') == 1, 'the header was not added exactly once')
        c.expect(0 <= log.find('Joining 2 parts') < log.find('Adding the device name header'),
                 'the parts were not joined before the header was added')
        c.note(f'one video of {duration:.1f} s')
    m.exit()


@scenario('regression', 'REG-03', 'REG-04', 'REG-05', 'REG-06', 'REG-07')
def connection_changes(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab), add_v660(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650, V660)
    with t.case('REG-03') as c:
        c.step('Turn the Wi-Fi of the device off for 30 s')
        lab.wifi('SIM-T650P', False)
        left_mirroring(m, T650)
        time.sleep(26)
        c.expect(m.session(P630) and m.session(V660), 'another device was removed')
        lab.wifi('SIM-T650P', True)
        m.mirrored(T650, timeout=90)
    with t.case('REG-05') as c:
        c.step('Unplug the USB cable, then plug it in again')
        lab.unplug(P630)
        m.gone(P630)
        c.expect(lab.window(T650) and lab.window(V660), 'another device was closed')
        lab.plug(P630)
        m.mirrored(P630)
    with t.case('REG-06') as c:
        c.step('Close the mirroring window')
        start = m.log_size()
        lab.close_window(P630)
        m.gone(P630, 20)
        m.wait_log('closed by user; removed from the list', 10, start)
        time.sleep(5)
        state = m.mirrored(T650, V660)
        c.expect(not m.row(P630, state), 'the closed device came back by itself')
    with t.case('REG-07') as c:
        c.step('Click Refresh')
        idle_scan(m)
        m.click('refresh')
        m.mirrored(P630)
    with t.case('REG-04') as c:
        c.step('Power the device off')
        lab.power_off(P630)
        seen = set()

        def removed():
            row = m.row(P630)
            seen.add(row['status'] if row else '')
            return row is None and not lab.window(P630)
        m.wait_for(removed, 60, 'the device to be removed')
        c.expect('Device restarting' not in seen, 'the device was shown as restarting')
        c.expect('was turned off; removed' in m.log(m.log_start), 'the log does not say the device was turned off')
    m.exit()


@scenario('regression', 'REG-08')
def unplug_recording(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-08') as c:
        c.step('Unplug the device while recording')
        time.sleep(4)
        m.record(P630)
        lab.unplug(P630)
        m.wait(lambda s: '(waiting for device)' in m.row(P630, s)['recording'], 30, 'REC ... (waiting for device)')
        time.sleep(35)
        c.expect(m.row(P630), 'the recording device was removed from the list')
        c.step('Stop recording')
        m.stop_recording(P630)
        duration = check_header(check_folder(lab, 1)[0])
        c.expect(duration > 6, f'only {duration:.1f} s was saved')
        m.gone(P630, 90)
    m.exit()


@scenario('regression', 'REG-09', 'REG-10', 'REG-11', 'REG-13', 'REG-14')
def panel_buttons(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab), add_v660(lab, mdns=False)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-13') as c:
        c.step('Connect with an invalid address')
        m.click('connect')
        m.dialog(contains='Connect Wi-Fi device')
        m.answer('Connect', address='not an address!')
        acknowledge(m, 'is not a valid address')
        c.step('Connect with an invalid port')
        m.click('connect')
        m.dialog(contains='Connect Wi-Fi device')
        m.answer('Connect', address='10.77.0.13:70000')
        acknowledge(m, 'is not a valid port')
        c.step('Connect to an address without a device')
        m.click('connect')
        m.dialog(contains='Connect Wi-Fi device')
        m.answer('Connect', address='10.77.0.99:5555')
        m.dialog(30, 'Could not connect to')
        m.answer('Cancel')
        m.wait(lambda s: not s['dialog'], 10, 'the message to close')
        c.step('Connect with a valid address and port')
        m.click('connect')
        m.dialog(contains='Connect Wi-Fi device')
        m.answer('Connect', address=V660)
        m.mirrored(V660)
    with t.case('REG-14') as c:
        c.step('Double-click the device twice')
        time.sleep(4)
        m.call('double_click', serial=P630)
        m.recording(P630)
        c.expect(not m.session(T650)['recording'], 'another device was recorded too')
        time.sleep(6)
        start = m.log_size()
        m.call('double_click', serial=P630)
        m.wait_log('Recording saved:', 90, start)
        m.quiet()
        check_header(check_folder(lab, 1)[0])
    with t.case('REG-11') as c:
        c.step('Disconnect the Wi-Fi device')
        m.click('disconnect', T650)
        m.wait(lambda s: m.row(T650, s) and m.row(T650, s)['status'] == 'Disconnected' and not lab.window(T650), 30,
               'the device to be disconnected')
        m.wait(lambda s: ['disconnect', T650] in lab.adb_calls(), 15, 'adb to be asked to disconnect')
        time.sleep(18)
        c.expect(not lab.window(T650), 'the device was connected again by itself')
    with t.case('REG-10') as c:
        c.step('Open the closed device again')
        m.select(T650)
        c.expect(m.state()['buttons']['open']['enabled'], 'the button is disabled')
        m.click('open')
        m.mirrored(T650)
    with t.case('REG-09') as c:
        c.step('Stop and close while recording')
        m.record(P630, seconds=6)
        start = m.log_size()
        m.click('close', P630)
        confirm(m, 'recording in progress')
        m.gone(P630)
        m.wait_log('Recording saved:', 90, start)
        m.quiet()
        for video in check_folder(lab, 2):
            check_header(video)
        c.expect('Stopped and closed; removed from the list' in m.log(start), 'the reason is not in the log')
        c.expect(lab.window(T650), 'another device was closed')
    m.exit()


@scenario('regression', 'REG-12')
def switch_connection(t):
    lab = t.lab()
    add_p630(lab, address=P630_WIFI, mdns=False)
    m = t.monitor(lab).start()
    m.mirrored(P630)
    with t.case('REG-12') as c:
        c.step('Switch to Wi-Fi')
        m.select(P630)
        c.expect(m.state()['buttons']['switch']['text'] == 'Switch to Wi-Fi', 'the button does not offer Wi-Fi')
        m.click('switch')
        m.mirrored(P630_WIFI, timeout=90)
        m.wait_for(lambda: not lab.window(P630), 20, 'the USB window to close')
        c.step('Switch to USB')
        m.select(P630_WIFI)
        c.expect(m.state()['buttons']['switch']['text'] == 'Switch to USB', 'the button does not offer USB')
        m.click('switch')
        m.mirrored(P630, timeout=90)
        m.wait_for(lambda: not lab.window(P630_WIFI), 20, 'the Wi-Fi window to close')
    m.exit()


@scenario('regression', 'REG-15', 'REG-16', 'REG-17', 'REG-18', 'REG-64')
def file_menu(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-64') as c:
        c.step('Look at the status bar')
        text = m.wait(lambda s: 'free' in s['status_bar'], 20, 'the free space')['status_bar']
        c.expect(str(lab.recordings) in text and re.search(r'\d+(\.\d+)? [KMGT]B free', text), f'it shows: {text}')
    with t.case('REG-15') as c:
        c.step('Recording > Start all, then Stop all')
        time.sleep(5)
        m.menu('Start all')
        m.recording(P630, T650)
        time.sleep(6)
        start = m.log_size()
        m.menu('Stop all')
        m.wait_log('Recording saved:', 120, start, 2)
        m.quiet()
        check_folder(lab, 2)
        check_header(file_of(lab, 'P630'))
        check_header(file_of(lab, 'T650p'), 360, 640)
    with t.case('REG-16') as c:
        c.step('File > Open recordings folder')
        m.menu('Open recordings folder')
        m.wait(lambda s: any(Path(p) == lab.recordings for p in s['opened']), 15, 'the recordings folder to open')
    with t.case('REG-18') as c:
        c.step('File > Open log')
        m.menu('Open log')
        m.wait(lambda s: any(Path(p) == m.log_file for p in s['opened']), 15, 'the log to open')
        c.expect('Recording saved' in m.log(), 'the log does not show recent activity')
        c.step('Record while another program has the log open')
        with open(m.log_file, 'rb') as handle:
            handle.read(1000)
            m.record(P630, seconds=6)
            m.stop_recording(P630)
    with t.case('REG-17') as c:
        c.step('Change the recordings folder and record')
        other = lab.root / 'other folder'
        other.mkdir()
        m.call('folder', path=str(other))
        m.menu('Change recordings folder...')
        m.wait(lambda s: Path(s['record_dir']) == other and str(other) in s['status_bar'], 20, 'the new folder')
        m.record(P630, seconds=6)
        m.stop_recording(P630)
        check_header(check_folder(lab, 1, other)[0])
        c.step('Restart the monitor')
        m.exit()
        m.start()
        c.expect(Path(m.state()['record_dir']) == other, 'the folder was not kept after the restart')
        m.exit()


@scenario('regression', 'REG-19', 'REG-20', 'REG-22', 'REG-23', 'REG-26')
def lists_and_windows(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab), add_v660(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650, V660)
    with t.case('REG-19') as c:
        m.select(P630)
        keys = ('title', 'connection', 'status', 'recording', 'logs')
        for column, name in enumerate(m.state()['columns']):
            c.step(f'Sort by {name}')
            m.call('sort', column=column)
            first = m.state()
            m.call('sort', column=column)
            second = m.state()
            c.expect(first['sort'][0] == column and first['sort'][1] != second['sort'][1], 'the order did not change')
            for state in (first, second):
                values = [r[keys[column]].casefold() for r in state['rows']]
                c.expect(values == sorted(values, reverse=state['sort'][1]), f'{name} is not sorted: {values}')
                chosen = [r['serial'] for r in state['rows'] if r['selected']]
                c.expect(chosen == [P630], f'the selection moved to {chosen}')
        m.call('sort', column=0)
        time.sleep(4)
        m.click('toggle')
        m.recording(P630)
        c.expect(not m.session(T650)['recording'] and not m.session(V660)['recording'], 'the wrong device is recorded')
        time.sleep(4)
        m.stop_recording(P630)
    with t.case('REG-26') as c:
        c.step('Select one device, then a second one')
        m.select(P630)
        c.expect(not m.state()['buttons']['combine']['enabled'], 'enabled with one device')
        m.select(P630, T650)
        c.expect(m.state()['buttons']['combine']['enabled'], 'disabled with two devices')
        m.select(P630, T650, V660)
        c.expect(m.state()['buttons']['combine']['enabled'], 'disabled with three devices')
    with t.case('REG-20') as c:
        c.step('Window > Arrange windows with windows that fit')
        before = {w['serial']: w['client'][2:] for w in lab.windows()}
        arranged = arrange(t, m, c)
        if arranged:
            windows = lab.windows()
            for window in windows:
                c.expect(all(abs(a - b) <= 2 for a, b in zip(window['client'][2:], before[window['serial']])),
                         f"{window['title']} was resized from {before[window['serial']]} to {window['client'][2:]}")
            x, y, w, h = m.state()['screen']
            left = min(i['frame'][0] for i in windows)
            right = max(i['frame'][0] + i['frame'][2] for i in windows)
            c.expect(abs((left + right) / 2 - (x + w / 2)) <= 40, 'the windows are not centered on the screen')
    if IS_MAC:
        with t.case('REG-22') as c:
            c.step('Window > Arrange windows')
            start = m.log_size()
            if arrange(t, m, c):
                c.note('The permission is granted on this runner; windows were arranged')
            else:
                c.expect('Accessibility' in m.log(start), 'the message does not explain the Accessibility permission')
    m.exit()
    if PLATFORM == 'Linux':
        with t.case('REG-23') as c:
            c.expect(arranged, 'the windows were not arranged on X11')
            c.step('Window > Arrange windows without an X11 display')
            lab = t.lab()
            add_p630(lab)
            m = t.monitor(lab, env={'DISPLAY': None, 'QT_QPA_PLATFORM': 'offscreen', 'XDG_SESSION_TYPE': 'wayland',
                                    'WAYLAND_DISPLAY': 'wayland-none'}).start()
            m.mirrored(P630)
            m.menu('Arrange windows')
            c.note(acknowledge(m, 'Cannot arrange device windows')['text'])
            m.exit()


@scenario('regression', 'REG-20', only=('Windows', 'Linux'))
def arrange_large(t):
    lab = t.lab()
    for index in range(3):
        lab.add(f'SIM-BIG{index}', f'BIG{index}', size=(480, 960), video=(360, 640))
    m = t.monitor(lab).start()
    m.mirrored('SIM-BIG0', 'SIM-BIG1', 'SIM-BIG2')
    with t.case('REG-20') as c:
        c.step('Window > Arrange windows with windows that are too large')
        arrange(t, m, c)
        for window in lab.windows():
            width, height = window['client'][2:]
            c.expect(abs(width / height - 0.5) < 0.03, f"{window['title']} was stretched to {width}x{height}")
    m.exit()


@scenario('regression', 'REG-24', 'REG-25', 'REG-31')
def combined_recordings(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-24', 'REG-31') as c:
        c.step('Record a P630 with a larger device')
        window = lab.window(P630)['client']
        c.expect(abs(window[2] / window[3] - 2 / 3) < 0.02, f'the P630 window is {window[2]}x{window[3]}')
        time.sleep(4)
        log = combined(m, c, 8, P630, T650)
        screens = sorted(s[2] / s[3] for s in combined_screens(combined_of(lab)))
        c.expect(len(screens) == 2, f'the combined video shows {len(screens)} screens instead of 2')
        for got, wanted in zip(screens, (360 / 640, 320 / 480)):
            c.expect(abs(got - wanted) < 0.03, f'a screen has the proportions {got:.3f} instead of {wanted:.3f}')
        check_folder(lab, 3)
        check_header(file_of(lab, 'P630'))
        check_header(file_of(lab, 'T650p'), 360, 640)
        c.expect(log.count('Adding the device name header') == 2, 'each device video must get one header')
        c.expect(log.find('Combined recording saved') < log.find('Adding the device name header'),
                 'the headers were added before the combined video was made, so it could show them twice')
    with t.case('REG-25') as c:
        c.step('Restart one device during a combined recording')
        shutil.rmtree(lab.recordings)
        lab.recordings.mkdir()
        m.click('combine', P630, T650)
        m.recording(P630, T650, text='REC combined')
        time.sleep(7)
        lab.reboot(P630)
        watch_restart(m, P630)
        m.wait(lambda s: '(part 2)' in m.row(P630, s)['recording'], 60, 'the second part of the recording')
        time.sleep(8)
        start = m.log_size()
        m.click('toggle', P630, T650)
        log = m.wait_log('Recording saved:', 180, start, 2)
        m.quiet(180)
        c.expect('Combined recording saved' in log, 'the combined video was not saved')
        _, _, whole = video_info(combined_of(lab))
        longest = check_header(file_of(lab, 'T650p'), 360, 640)
        c.expect(whole >= longest - 2, f'the combined video lasts {whole:.1f} s but one device recorded {longest:.1f} s')
        c.expect(check_header(file_of(lab, 'P630')) > 13, 'a part of the restarted device is missing')
        check_folder(lab, 3)
    m.exit()


@scenario('regression', 'REG-27', 'REG-34')
def without_ffmpeg(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab, no_ffmpeg=True).start()
    m.mirrored(P630, T650)
    with t.case('REG-34') as c:
        c.step('Record 10 s and stop')
        time.sleep(4)
        m.record(P630, seconds=10)
        started = time.monotonic()
        m.stop_recording(P630, timeout=40)
        c.expect(time.monotonic() - started < 20, 'saving took too long')
        width, height, duration = video_info(check_folder(lab, 1)[0])
        c.expect((width, height) == (320, 480), f'the video is {width}x{height}')
        c.expect(duration > 8, f'the video lasts only {duration:.1f} s')
    with t.case('REG-27') as c:
        c.step('Record combined and stop')
        m.click('combine', P630, T650)
        m.recording(P630, T650, text='REC combined')
        time.sleep(6)
        start = m.log_size()
        m.click('toggle', P630, T650)
        m.wait_log('Recording saved', 60, start, 2)
        m.wait_log('Combined recording skipped: ffmpeg was not found', 30, start)
        m.quiet()
        check_folder(lab, 3)
    m.exit()


@scenario('regression', 'REG-28')
def recording_header(t):
    lab = t.lab()
    add_p630(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630)
    with t.case('REG-28') as c:
        c.step('Record 30 s, stop and watch the status bar')
        time.sleep(4)
        m.record(P630, seconds=30)
        start = m.log_size()
        m.click('toggle', P630)
        m.wait(lambda s: 'Adding device name header' in s['status_bar'], 60, '"Adding device name header" to show')
        m.wait_log('Recording saved:', 90, start)
        m.quiet()
        duration = check_header(check_folder(lab, 1)[0])
        c.expect(29 <= duration <= 45, f'the video lasts {duration:.1f} s instead of about 30 s')
    m.exit()


@scenario('regression', 'REG-29')
def rotation(t):
    lab = t.lab()
    add_p630(lab)
    lab.change(P630, rotated=False)
    m = t.monitor(lab).start()
    m.mirrored(P630)
    with t.case('REG-29') as c:
        c.step('Rotate the device during the recording')
        time.sleep(4)
        m.record(P630, seconds=6)
        lab.change(P630, rotated=True)
        time.sleep(6)
        lab.change(P630, rotated=False)
        time.sleep(6)
        m.stop_recording(P630)
        path = check_folder(lab, 1)[0]
        duration = check_header(path)
        c.expect(duration > 15, f'the video lasts only {duration:.1f} s')
        width, height, pixels = frame(path, duration / 2)
        header = height - 480
        filled = [max(pixels[y * width:(y + 1) * width]) - min(pixels[y * width:(y + 1) * width]) > 30
                  for y in range(header, height)]
        blocks = runs(filled, 40, 6)
        c.expect(len(blocks) == 1 and abs((blocks[0][1] - blocks[0][0]) - 213) <= 8,
                 f'the rotated part is not shown whole: {blocks}')
        c.note('Simulated rotation')
    m.exit()


@scenario('regression', 'REG-32')
def stop_then_exit(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-32') as c:
        c.step('Stop two recordings and exit at once')
        time.sleep(4)
        m.record(P630, T650, seconds=15)
        m.click('toggle')
        m.menu('Exit')
        m.wait_exit()
        check_folder(lab, 2)
        c.expect(check_header(file_of(lab, 'P630')) > 13, 'the P630 video is too short')
        c.expect(check_header(file_of(lab, 'T650p'), 360, 640) > 13, 'the T650p video is too short')
        c.step('Exit while a message is open')
        m.start()
        m.mirrored(P630, T650)
        m.click('connect')
        m.dialog(contains='Connect Wi-Fi device')
        m.answer('Connect', address='10.77.0.99:5555')
        m.dialog(30, 'Could not connect to')
        m.menu('Exit')
        m.wait_exit(45)
        c.expect(not lab.windows(), 'mirroring windows are left')


@scenario('regression', 'REG-33', 'REG-42')
def hidden_panel(t):
    lab = t.lab()
    add_p630(lab)
    m = t.monitor(lab)
    with t.case('REG-33') as c:
        c.step('Record without a panel, stop and close the window')
        m.start(no_panel=True)
        m.mirrored(P630)
        c.expect(m.state()['panel'] is None, 'the panel is shown')
        time.sleep(5)
        m.command('start-recording')
        m.recording(P630)
        time.sleep(12)
        m.command('stop-recording')
        lab.close_window(P630)
        m.wait_exit()
        c.expect(check_header(check_folder(lab, 1)[0]) > 9, 'the video is too short')
    with t.case('REG-42') as c:
        c.step('Close every window')
        lab = t.lab()
        add_p630(lab), add_t650(lab)
        m = t.monitor(lab).start(no_panel=True)
        m.mirrored(P630, T650)
        lab.close_window(P630)
        m.gone(P630)
        time.sleep(4)
        c.expect(m.running() and lab.window(T650), 'the monitor ended while a device was still mirrored')
        lab.close_window(T650)
        m.wait_exit(60)


@scenario('regression', 'REG-35', only=('Windows', 'macOS'))
def locked_video(t):
    lab = t.lab()
    add_p630(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630)
    with t.case('REG-35') as c:
        c.step('Open the video while the header is added')
        c.allow('Could not replace')
        time.sleep(4)
        m.record(P630, seconds=20)
        start = m.log_size()
        m.click('toggle', P630)
        m.wait_log('Adding the device name header', 60, start)
        path = check_name(lab)
        with hold_open(path):
            m.wait_log('Recording saved', 120, start)
            m.quiet()
        width, height, duration = video_info(check_folder(lab, 1)[0])
        c.expect(duration > 18, f'the video lasts only {duration:.1f} s')
        if IS_WINDOWS:
            c.expect((width, height) == (320, 480), f'the original video was changed to {width}x{height}')
            c.expect('without the device name header' in m.log(start), 'the reason is not in the log')
        m.mirrored(P630)
        m.record(P630, seconds=5)
        m.stop_recording(P630)
        c.expect(len(lab.videos()) == 2, 'the monitor does not record anymore')
    m.exit()


def check_name(lab):
    files = [f for f in lab.videos() if not LEFTOVERS.search(f.name)]
    if len(files) != 1:
        raise CaseFailed(f'expected one recording but found {[f.name for f in files]}')
    return files[0]


@contextlib.contextmanager
def hold_open(path):
    if not IS_WINDOWS:
        with open(path, 'rb') as handle:
            handle.read(1000)
            yield
        return
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise CaseFailed('the video could not be opened for the test')
    try:
        yield
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


@scenario('regression', 'REG-36', 'REG-37', 'REG-38')
def user_guide(t):
    lab = t.lab()
    m = t.monitor(lab, private_stage=True).start()
    m.command('show-panel')
    m.wait(lambda s: s['panel'] and s['panel']['visible'], 60, 'the control panel')
    with t.case('REG-36') as c:
        m.menu('User guide')
        m.wait(lambda s: s['guide'], 30, 'the user guide')
        links = m.call('links')
        contents = [(i, link) for i, link in enumerate(links) if link['href'].startswith('#')]
        c.expect(len(contents) >= 5, f'only {len(contents)} contents links were found')
        broken = sorted({link['href'] for _, link in contents if not link['target']})
        c.expect(not broken, f'links without a target: {", ".join(broken)}')
        for index, link in contents[1:12:3]:
            c.step(f"Click {link['text']}")
            result = m.call('link', index=index)
            c.expect(result['near'], f"{link['href']} did not jump to its section")
        web = next((i for i, link in enumerate(links) if link['href'].startswith('http')), None)
        c.expect(web is not None, 'the guide has no web link')
        c.step(f"Click {links[web]['href']}")
        before = m.state()['guide']['file']
        m.call('link', index=web)
        state = m.wait(lambda s: s['external'], 15, 'the browser to open')
        c.expect(state['external'][-1].rstrip('/') == links[web]['href'].rstrip('/'), f"opened {state['external']}")
        c.expect(state['guide']['file'] == before, 'the web page opened inside the guide')
    with t.case('REG-37') as c:
        c.step('Help > User guide again')
        m.menu('User guide')
        time.sleep(1.5)
        c.expect(m.state()['guide']['count'] == 1, 'a second guide window opened')
        m.call('close_dialogs')
        m.wait(lambda s: not s['guide'], 10, 'the guide to close')
    with t.case('REG-38') as c:
        c.step('Remove the guide file, then Help > User guide')
        for path in m.stage.glob('*guide*.html'):
            path.unlink()
        m.menu('User guide')
        acknowledge(m, 'was not found')
        c.expect(m.running() and not m.state()['guide'], 'the monitor does not run normally afterwards')
    m.exit()


@scenario('regression', 'REG-39', 'REG-40', 'REG-49')
def update_check(t):
    lab = t.lab()
    add_p630(lab)
    m = t.monitor(lab, release=None).start()
    m.mirrored(P630)
    with t.case('REG-39') as c:
        c.step('Check when there is no newer release')
        m.menu('Check for updates')
        acknowledge(m, 'You have the latest version')
        c.step('Check when the published release is older')
        published = {'published': '2019-01-01T00:00:00Z'} if IS_WINDOWS else {}
        m.call('update', release=release('qa-v1.0.0-1-gabcdef01', **published))
        m.menu('Check for updates')
        acknowledge(m, 'You have the latest version')
        c.step('Check when there is a newer release')
        m.call('update', release=release())
        m.menu('Check for updates')
        c.expect('New things' in m.dialog(contains='is available')['text'], 'the release notes are not shown')
        m.answer('No')
        m.wait(lambda s: not s['dialog'], 10, 'the message to close')
        c.step('Check when the server cannot be reached')
        m.call('update', release={'error': 'no network'})
        m.menu('Check for updates')
        acknowledge(m, 'Could not check for updates')
        c.expect(m.running(), 'the monitor ended')
    with t.case('REG-40') as c:
        c.step('Turn the automatic check on and restart')
        c.expect(not m.state()['menu']['Check for updates automatically']['checked'], 'it is already on')
        m.menu('Check for updates automatically')
        m.wait(lambda s: s['menu']['Check for updates automatically']['checked'], 10, 'the check mark')
        m.exit()
        m.start()
        m.wait_log('Update check:', 60)
        m.mirrored(P630)
        c.expect(m.state()['menu']['Check for updates automatically']['checked'], 'the setting was not kept')
        c.step('Turn it off and restart')
        m.menu('Check for updates automatically')
        m.wait(lambda s: not s['menu']['Check for updates automatically']['checked'], 10, 'the check mark to clear')
        m.exit()
        m.start()
        m.mirrored(P630)
        time.sleep(8)
        c.expect('Update check' not in m.log(m.log_start), 'updates were checked although it is off')
        c.expect(not m.state()['menu']['Check for updates automatically']['checked'], 'the setting was not kept')
        m.exit()
    with t.case('REG-49') as c:
        c.step('Start with the automatic check on and --no-update-check')
        m.seed(AutoUpdateCheck=True)
        m.start(no_update_check=True)
        m.mirrored(P630)
        time.sleep(8)
        c.expect('Update' not in m.log(m.log_start).replace('no-update', ''), 'updates were checked')
        m.exit()


@scenario('regression', 'REG-41')
def tray_menu(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-41') as c:
        c.expect(m.state()['tray'] and m.state()['tray']['visible'], 'there is no tray icon')
        c.step('Start and stop a recording from the device menu')
        time.sleep(4)
        m.tray('Start recording', 'P630')
        m.recording(P630)
        c.expect(any('[REC]' in i['text'] for i in m.state()['tray']['items']), 'the tray menu does not show [REC]')
        time.sleep(4)
        start = m.log_size()
        m.tray('Stop recording', 'P630')
        m.wait_log('Recording saved:', 90, start)
        m.quiet()
        c.step('Arrange device windows')
        start = m.log_size()
        m.tray('Arrange device windows')
        m.wait_for(lambda: 'Arranged 2 device window(s).' in m.log(start) or 'Cannot arrange' in m.log(start), 20,
                   'the windows to be arranged')
        if m.state()['dialog']:
            acknowledge(m, 'Cannot arrange')
        c.step('Show control panel')
        m.call('hide_panel')
        m.wait(lambda s: not s['panel']['visible'], 10, 'the panel to hide')
        m.tray('Show control panel')
        m.wait(lambda s: s['panel']['visible'], 10, 'the panel to show')
        c.step('Double-click the tray icon')
        m.call('hide_panel')
        m.wait(lambda s: not s['panel']['visible'], 10, 'the panel to hide')
        m.call('tray_double_click')
        m.wait(lambda s: s['panel']['visible'], 10, 'the panel to show')
        c.step('Stop and close from the device menu')
        m.tray('Stop and close', 'T650p')
        m.gone(T650)
        c.step('Exit')
        m.tray('Exit')
        m.wait_exit()


@scenario('regression', 'REG-43', only=('Windows',))
def sign_out(t):
    lab = t.lab()
    add_p630(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630)
    with t.case('REG-43') as c:
        c.step('End the Windows session while recording')
        time.sleep(4)
        m.record(P630)
        m.call('end_session')
        m.wait_exit()
        width, _, duration = video_info(check_folder(lab, 1)[0])
        c.expect(width == 320 and duration > 6, f'the video lasts only {duration:.1f} s')
        c.expect('session is ending' in m.log(m.log_start), 'the monitor did not notice the sign-out')


@scenario('regression', 'REG-44', 'REG-45', 'REG-46', 'REG-51')
def start_options(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    lab.connect(T650)
    m = t.monitor(lab)
    with t.case('REG-51') as c:
        c.step('List the devices')
        m.seed()
        code, text = m.cli(*m.arguments({'list': True}))
        c.expect(code == 0, f'exit code {code}: {text[-300:]}')
        c.expect(P630 in text and T650 in text and 'P630' in text, f'printed: {text}')
        c.expect('Monitor started' not in m.log() and not lab.windows(), 'a monitor was started')
    with t.case('REG-44') as c:
        c.step('Start for one device')
        m.start(serial=P630)
        m.mirrored(P630)
        time.sleep(12)
        c.expect([s['serial'] for s in m.state()['sessions']] == [P630], 'other devices are used too')
        c.step('Unplug it for longer than the removal time')
        lab.unplug(P630)
        time.sleep(40)
        c.expect(m.row(P630), 'the device was removed from the list')
        lab.plug(P630)
        m.mirrored(P630)
        m.exit()
    with t.case('REG-45', 'REG-46') as c:
        c.step('Start with --record and --record-dir')
        folder = lab.root / 'from option'
        m.start(record=True, record_dir=folder)
        m.mirrored(P630, T650)
        m.recording(P630, T650)
        time.sleep(6)
        m.exit()
        check_folder(lab, 2, folder)
        check_header(file_of(lab, 'P630', folder))
        check_header(file_of(lab, 'T650p', folder), 360, 640)
        c.expect(not lab.videos(), 'recordings were saved in the default folder')
        c.step('Start with --record while a device uses USB and Wi-Fi and the encoder of another is busy')
        lab.change(P630, address=P630_WIFI, tcp=True, mdns=False)
        lab.connect(P630_WIFI)
        lab.change('SIM-T650P', encoder_busy=True, encoders_unlisted=True)
        folder = lab.root / 'second start'
        m.start(record=True, record_dir=folder)
        m.mirrored(P630, T650)
        m.recording(P630, T650, timeout=90)
        time.sleep(6)
        c.expect(not any(P630_WIFI in call for call in lab.calls('scrcpy.log')), 'one device was opened twice')
        m.exit()
        check_folder(lab, 2, folder)


@scenario('regression', 'REG-47')
def no_discovery(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab), add_v660(lab)
    lab.connect(T650)
    m = t.monitor(lab)
    with t.case('REG-47') as c:
        c.step('Start with --no-discovery')
        m.start(no_discovery=True)
        m.mirrored(P630, T650)
        lab.wifi('SIM-T650P', False)
        left_mirroring(m, T650)
        time.sleep(38)
        c.expect(m.row(T650), 'the Wi-Fi device was removed from the list')
        lab.wifi('SIM-T650P', True)
        m.mirrored(T650, timeout=90)
        c.expect('Scanning' not in m.log(m.log_start), 'the network was scanned')
        c.expect(not m.session(V660), 'a device that was not connected was added')
        c.expect(['mdns', 'services'] not in lab.adb_calls(), 'the network was searched for devices')
        m.exit()


@scenario('regression', 'REG-48', 'REG-50', 'REG-56')
def no_tray_and_commands(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab)
    with t.case('REG-48') as c:
        c.step('Start with --no-tray')
        m.start(no_tray=True)
        state = m.mirrored(P630, T650)
        c.expect(not state['tray'], 'a tray icon is shown')
        c.expect(state['panel'] and state['panel']['visible'], 'the panel is not shown')
        m.close_x()
        m.wait_exit()
    with t.case('REG-56') as c:
        c.step('Open the control panel')
        m.start()
        state = m.mirrored(P630, T650)
        c.expect(state['columns'] == ['Device', 'Connection', 'Status', 'Recording', 'Device logs'],
                 f"the columns are {state['columns']}")
        c.expect(all(not r['logs'] for r in state['rows']), 'the column is not empty while nothing is logged')
    with t.case('REG-50') as c:
        time.sleep(4)
        c.step('--command start-recording')
        m.command('start-recording')
        m.recording(P630, T650)
        time.sleep(5)
        c.step('--command stop-recording')
        start = m.log_size()
        m.command('stop-recording')
        m.wait_log('Recording saved:', 120, start, 2)
        m.quiet()
        c.step('--command show-panel')
        m.call('hide_panel')
        m.wait(lambda s: not s['panel']['visible'], 10, 'the panel to hide')
        m.command('show-panel')
        m.wait(lambda s: s['panel']['visible'], 15, 'the panel to show')
        c.step('--command exit')
        m.command('exit')
        m.wait_exit()
        code, text = m.cli(*m.arguments({'command': 'Exit' if IS_WINDOWS else 'exit'}))
        c.expect(code == 1 and 'not running' in text, f'without a running monitor it answers {code}: {text}')


@scenario('regression', 'REG-55', only=('Linux',), tray=False)
def desktop_without_tray(t):
    lab = t.lab()
    add_p630(lab)
    m = t.monitor(lab)
    with t.case('REG-55') as c:
        c.step('Start on a desktop without a tray')
        m.start()
        state = m.mirrored(P630)
        c.expect(state['panel'] and state['panel']['visible'], 'the panel is not shown')
        c.expect(not state['tray'], 'a tray icon was found')
        m.close_x()
        m.wait_exit()


def log_of(lab, model):
    files = sorted((lab.logs / model).glob('logs_*.txt'))
    if len(files) != 1:
        raise CaseFailed(f'expected one log for {model} but found {[f.name for f in files]}')
    return files[0]


def read(path):
    return Path(path).read_text(encoding='utf-8-sig')


def wait_text(m, path, text, timeout=30, count=1):
    return m.wait_for(lambda: Path(path).exists() and read(path).count(text) >= count and read(path), timeout,
                      f'"{text}" in {Path(path).name}')


def logcats(lab):
    found = []
    for process in lab.processes():
        with contextlib.suppress(psutil.Error):
            if 'logcat' in process.cmdline():
                found.append(process.pid)
    return found


def check_format(path):
    bad = [line for line in read(path).splitlines()
           if line.strip() and not LOG_ENTRY.match(line) and not MARKER.match(line) and not line.startswith(' ' * 20)]
    if bad:
        raise CaseFailed(f'{Path(path).name} has lines that are not in the Logcat format: {bad[0][:200]}')


@scenario('regression', 'REG-57', 'REG-58', 'REG-59', 'REG-60', 'REG-61', 'REG-62', 'REG-63', 'REG-66')
def device_logs(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab, apps=())
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REG-66') as c:
        c.step('Choose an app')
        m.menu('Choose apps for per-app logs...')
        dialog = m.dialog(60, 'Apps for per-app logs')
        names = [i['package'] for i in dialog['items']]
        c.expect(names[:2] == [PA, PIA], f'the list starts with {names[:2]}')
        c.expect('com.example.installed' in names, 'installed apps are missing')
        m.answer('OK', apps=[PA])
        m.wait_for(lambda: m.settings().get('LogApps') in ([PA], PA), 15, 'the choice to be saved')
        c.step('Change the choice and cancel')
        m.menu('Choose apps for per-app logs...')
        dialog = m.dialog(60, 'Apps for per-app logs')
        c.expect([i['package'] for i in dialog['items'] if i['checked']] == [PA], 'the choice was not kept')
        m.answer('Cancel', apps=[PIA])
        m.wait(lambda s: not s['dialog'], 10, 'the window to close')
        c.expect(m.settings().get('LogApps') in ([PA], PA), 'Cancel changed the choice')
    with t.case('REG-58') as c:
        c.step('Start device logs')
        m.click('logs', P630, T650)
        pattern = re.compile(r'^Logging \d\d:\d\d:\d\d - \d')
        first = m.wait(lambda s: all(pattern.match(r['logs']) for r in s['rows']), 40, 'Logging hh:mm:ss - <size>')
        size = log_of(lab, 'P630').stat().st_size
        time.sleep(8)
        c.expect(m.row(P630)['logs'] != m.row(P630, first)['logs'], 'the column does not change')
        c.expect(log_of(lab, 'P630').stat().st_size > size, 'the log does not grow')
        c.note(m.row(P630)['logs'])
    with t.case('REG-59') as c:
        c.step('Compare a device with and without the apps')
        text = wait_text(m, log_of(lab, 'P630'), 'APP STATUS')
        c.expect('LOGGING STARTED' in text, 'LOGGING STARTED is missing')
        c.expect(re.search(rf'APP STATUS: PA \({re.escape(PA)}\) running \(pid \d+\)', text), 'PA is not shown as running')
        text = wait_text(m, log_of(lab, 'T650p'), 'APP STATUS')
        c.expect(text.count('not running') >= 2, 'the apps are not shown as not running')
    with t.case('REG-60') as c:
        c.step('Look for the file of the chosen app')
        path = lab.logs / 'P630' / PA / log_of(lab, 'P630').name
        text = wait_text(m, path, PA)
        others = [line for line in text.splitlines() if LOG_ENTRY.match(line) and PA not in line]
        c.expect(not others, f'entries of other apps are in it: {others[:1]}')
        c.expect(not (lab.logs / 'P630' / PIA).exists(), 'a file was made for an app that was not chosen')
        c.expect(not (lab.logs / 'T650p' / PA).exists(), 'a file was made where the app never runs')
    with t.case('REG-61') as c:
        c.step('Stop and start the app')
        old = lab.devices[P630]['apps'][PA]
        lab.app(P630, PA, False)
        text = wait_text(m, log_of(lab, 'P630'), 'APP STOPPED: PA')
        c.expect(re.search(rf'APP STOPPED: PA .*pid {old} - \S', text), 'the pid or the reason is missing')
        new = lab.app(P630, PA, True)
        wait_text(m, log_of(lab, 'P630'), 'APP STARTED: PA')
        c.expect(re.search(rf'APP STARTED: PA .*pid {new}', read(log_of(lab, 'P630'))), 'the new pid is missing')
    with t.case('REG-62') as c:
        c.step('Open the log and its folder')
        m.select(P630)
        m.menu('Open device log of selected device')
        m.wait(lambda s: any(Path(p) == log_of(lab, 'P630') for p in s['opened']), 15, 'the log to open')
        m.menu('Open device logs folder')
        m.wait(lambda s: any(Path(p) == lab.logs for p in s['opened']), 15, 'the folder to open')
    with t.case('REG-57', 'REG-63') as c:
        c.step('Stop device logs')
        m.click('logs', P630, T650)
        m.wait(lambda s: all(not r['logs'] for r in s['rows']), 30, 'the logs to stop')
        files = [log_of(lab, 'P630'), log_of(lab, 'T650p'), lab.logs / 'P630' / PA / log_of(lab, 'P630').name]
        for path in files:
            wait_text(m, path, 'LOGGING STOPPED', 15)
            c.expect('LOGGING STOPPED' in read(path).strip().splitlines()[-1], f'{path.name} does not end with it')
            check_format(path)
        c.expect(re.fullmatch(r'logs_P630_SIM-P630_\d{8}_\d{6}\.txt', files[0].name), f'the name is {files[0].name}')
        sizes = [f.stat().st_size for f in files]
        m.wait_for(lambda: not logcats(lab), 15, 'adb logcat to stop')
        time.sleep(3)
        c.expect(sizes == [f.stat().st_size for f in files], 'a file still grows')
    m.exit()


@scenario('regression', 'REG-65', 'REG-67')
def device_logs_everywhere(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)

    def logging(*serials):
        return m.wait(lambda s: {x['serial'] for x in s['sessions'] if x['logging']} == set(serials), 30,
                      f'device logs on {", ".join(serials) or "no device"}')
    with t.case('REG-65') as c:
        c.step('Start and stop on all devices')
        m.menu('Start device logs on all devices')
        logging(P630, T650)
        m.wait_for(lambda: len(logcats(lab)) >= 2, 30, 'adb logcat to run')
        m.menu('Stop device logs on all devices')
        logging()
        c.step('Start and stop from the command line')
        m.command('start-logs', P630)
        logging(P630)
        m.command('stop-logs')
        logging()
        m.wait_for(lambda: not logcats(lab), 15, 'adb logcat to stop')
    with t.case('REG-67') as c:
        c.step('Restart the device while logging')
        shutil.rmtree(lab.logs)
        m.click('logs', P630)
        logging(P630)
        path = m.wait_for(lambda: next(iter(sorted((lab.logs / 'P630').glob('logs_*.txt'))), None), 20, 'the log')
        wait_text(m, path, 'APP STATUS')
        time.sleep(5)
        lab.reboot(P630)
        watch_restart(m, P630)
        text = wait_text(m, path, 'APP STATUS', 60, 2)
        order = [text.find(x) for x in ('DEVICE DISCONNECTED', 'DEVICE RESTARTED')] + [text.rfind('APP STATUS')]
        c.expect(-1 not in order and order == sorted(order), 'the restart is not described in the right order')
        size = path.stat().st_size
        time.sleep(5)
        c.expect(path.stat().st_size > size, 'the log does not continue')
        c.expect(path == log_of(lab, 'P630'), 'a second file was made')
    m.exit()


@scenario('regression', 'REG-68')
def disk_space(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    gigabyte = 1024 ** 3
    with t.case('REG-68') as c:
        c.step('Low space: start and cancel')
        time.sleep(4)
        m.call('free', bytes=int(1.5 * gigabyte))
        m.click('toggle', P630)
        m.dialog(contains='is free on the drive')
        m.answer('Cancel')
        m.wait(lambda s: not s['dialog'], 10, 'the message to close')
        time.sleep(1)
        c.expect(not m.session(P630)['recording'], 'it records although Cancel was chosen')
        c.step('Low space: record anyway')
        m.click('toggle', P630)
        m.dialog(contains='record here anyway')
        m.answer('No')
        m.recording(P630)
        m.wait(lambda s: 'low disk space' in s['status_bar'], 40, 'the low disk space warning')
        time.sleep(5)
        c.step('Critical space: the recording must stop and be saved')
        start = m.log_size()
        m.call('free', bytes=300 * 1024 ** 2)
        m.wait(lambda s: not m.session(P630, s)['recording'], 60, 'the recording to stop')
        m.wait_log('Recording saved', 90, start)
        m.quiet()
        check_folder(lab, 1)
        video_info(lab.videos()[0])
        warnings = [line for line in m.log(start).splitlines() if 'Recording stopped: only' in line]
        c.expect(len(warnings) == 1, f'{len(warnings)} warnings instead of one: {warnings}')
        c.step('Critical space: start again')
        time.sleep(5)
        m.click('toggle', P630)
        m.dialog(contains='Choose another recordings folder?')
        m.answer('No')
        m.wait(lambda s: not s['dialog'], 10, 'the message to close')
        c.expect(not m.session(P630)['recording'], 'it records with critical space')
        c.step('Enough space again')
        m.call('free', bytes=None)
        m.wait(lambda s: 'low disk space' not in s['status_bar'], 60, 'the warning to disappear')
        m.record(P630, seconds=5)
        m.stop_recording(P630)
    m.exit()


@scenario('regression', 'REG-69')
def sleeping_device(t):
    lab = t.lab()
    add_t650(lab, asleep=True)
    m = t.monitor(lab)
    with t.case('REG-69') as c:
        c.step('Start with the device asleep')
        m.start()
        m.mirrored(T650, timeout=90)
        keys = ' '.join(' '.join(call) for call in lab.adb_calls() if any('KEYCODE' in part for part in call))
        c.expect('KEYCODE_POWER' in keys, 'the device was not woken with POWER')
        c.expect('KEYCODE_WAKEUP' not in keys, 'KEYCODE_WAKEUP was sent')
        c.note('Simulated; the effect on a real T650p must be checked by hand')
        m.exit()


@scenario('regression', 'REG-70', limit=600)
def screen_recorder(t):
    lab = t.lab()
    add_p630(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630)
    folder = lab.recordings / 'Screen Recordings'
    with t.case('REG-70') as c:
        modes = [('monitor', '', 'Screen 1'), ('rect', '', 'Rectangle'), ('mouse', '640x480', 'Around mouse'),
                 ('window', f'serial:{P630}', 'P630'), ('all', '', 'Full screen')]
        for number, (mode, target, label) in enumerate(modes, 1):
            c.step(f'Record: {label}')
            if mode == 'monitor':
                target = m.call('screen', action='displays')[0]
            start = m.log_size()
            m.call('screen', action='open', mode=mode, target=target, label=label)
            m.wait_log('Screen recorder opened', 20, start)
            m.wait_for(lambda: m.call('screen', action='status')['open'], 20, 'the recorder toolbar')
            time.sleep(1)
            m.call('screen', action='rec')
            m.wait_log('Screen recording started', 30, start)
            time.sleep(3)
            if mode == 'window':
                lab.move_window(P630, 200, 120)
            if number == 1:
                m.call('screen', action='pause')
                m.wait_log('Screen recording paused', 20, start)
                time.sleep(1.5)
                m.call('screen', action='pause')
                m.wait_log('Screen recording resumed', 20, start)
            time.sleep(3)
            m.call('screen', action='shot')
            m.wait_log('Screenshot saved', 20, start)
            m.call('screen', action='rec')
            m.wait_log('Saving the screen recording', 30, start)
            m.wait_for(lambda: len(lab.videos('Screen_Capture_*.mp4')) == number and not any(
                LEFTOVERS.search(p.name) for p in folder.iterdir()), 60, 'the video')
            m.wait_for(lambda: not m.call('screen', action='status')['recording'], 30, 'the recording to end')
            time.sleep(1)
            m.call('screen', action='close')
            m.wait_for(lambda: not m.call('screen', action='status')['open'], 20, 'the recorder to close')
        videos = check_folder(lab, len(modes), folder)
        for video in videos:
            width, height, duration = video_info(video)
            c.expect(duration > 3, f'{video.name} lasts only {duration:.1f} s')
        shots = list(folder.glob('Screenshot_*.png'))
        c.expect(len(shots) == len(modes), f'{len(shots)} screenshots instead of {len(modes)}')
    m.exit()


@scenario('regression', 'REL-01')
def upgrade(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab, mdns=False)
    m = t.monitor(lab)
    with t.case('REL-01') as c:
        c.step('Start with the settings and recordings of an older version')
        m.data.mkdir(parents=True, exist_ok=True)
        old = lab.root / 'old recordings'
        (old / 'P630').mkdir(parents=True)
        kept = old / 'P630' / 'Screen_Recording_P630_20250101_101010.mp4'
        kept.write_bytes(b'recording of an older version')
        partial = old / 'P630' / 'Screen_Recording_P630_20250101_111111_part01.mp4'
        partial.write_bytes(b'part of an older version')
        m.settings_file.write_text(json.dumps({'AutoUpdateCheck': False, 'RecordDir': str(old),
                                               'UnknownOldSetting': 'kept'}), encoding='utf-8')
        m.wifi_file.write_text(json.dumps([T650]), encoding='utf-8')
        m.start()
        m.mirrored(P630, T650)
        c.expect(Path(m.state()['record_dir']) == old, 'the recordings folder of the older version is not used')
        m.record(P630, seconds=6)
        m.stop_recording(P630)
        m.menu('Check for updates automatically')
        m.wait_for(lambda: m.settings().get('AutoUpdateCheck') is True, 10, 'the setting to be saved')
        c.expect(m.settings().get('RecordDir') == str(old), 'the recordings folder was lost when settings were saved')
        c.expect(m.settings().get('UnknownOldSetting') == 'kept', 'a setting of another version was removed')
        c.expect(kept.read_bytes() == b'recording of an older version' and partial.exists(),
                 'recordings of the older version were changed')
        m.exit()
        for text, name in ((b'{ not json', 'damaged'), (b'', 'empty')):
            c.step(f'Start with {name} settings files')
            m.settings_file.write_bytes(text)
            m.wifi_file.write_bytes(text)
            lab.connect(T650)
            m.start(record_dir=lab.recordings)
            m.mirrored(P630, T650)
            m.exit()


@scenario('regression', 'REL-02', limit=600)
def responsiveness(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab), add_v660(lab)
    for index in range(3):
        lab.add(f'SIM-MORE{index}', f'MORE{index}', size=(200, 300), video=(320, 480))
    serials = [P630, T650, V660] + [f'SIM-MORE{i}' for i in range(3)]
    m = t.monitor(lab)
    with t.case('REL-02') as c:
        c.step('Work with six devices for a while')
        m.start()
        m.mirrored(*serials, timeout=120)
        idle_scan(m)
        time.sleep(5)
        process = psutil.Process(m.state()['pid'])
        m.slowest = (0.0, '')
        process.cpu_percent()
        memory = process.memory_info().rss
        end = time.monotonic() + 45
        while time.monotonic() < end:
            m.state()
            time.sleep(0.5)
        cpu = process.cpu_percent()
        growth = (process.memory_info().rss - memory) / 1024 ** 2
        c.note(f'slowest answer {m.slowest[0]:.2f} s, processor {cpu:.0f}%, memory {growth:+.0f} MB')
        c.expect(m.slowest[0] < 2.5, f'the window did not react for {m.slowest[0]:.1f} s')
        c.expect(cpu < 80, f'the monitor uses {cpu:.0f}% of a processor while idle')
        c.expect(growth < 60, f'the memory grew by {growth:.0f} MB in 45 s')
        c.step('Start and stop everything repeatedly')
        for _ in range(3):
            m.menu('Start device logs on all devices')
            m.wait(lambda s: all(x['logging'] for x in s['sessions']), 30, 'all device logs to start')
            m.menu('Stop device logs on all devices')
            m.wait(lambda s: not any(x['logging'] for x in s['sessions']), 30, 'all device logs to stop')
        m.exit()


@scenario('regression', 'REL-03')
def adb_trouble(t):
    lab = t.lab()
    add_p630(lab), add_t650(lab)
    m = t.monitor(lab).start()
    m.mirrored(P630, T650)
    with t.case('REL-03') as c:
        c.step('adb fails for a while')
        broken = lab.root / 'adb-broken'
        broken.write_text('0')
        time.sleep(8)
        m.state()
        broken.unlink()
        m.mirrored(P630, T650, timeout=90)
        c.step('adb hangs for a while')
        broken.write_text('4')
        m.slowest = (0.0, '')
        end = time.monotonic() + 15
        while time.monotonic() < end:
            m.state()
            time.sleep(0.3)
        broken.unlink()
        c.note(f'slowest answer while adb hung: {m.slowest[0]:.1f} s')
        c.expect(m.slowest[0] < 3, f'the window froze for {m.slowest[0]:.1f} s')
        m.mirrored(P630, T650, timeout=90)
        c.step('One device stops answering')
        hung = lab.root / 'shell-hung'
        hung.write_text('SIM-V660P')
        add_v660(lab)
        m.wait(lambda s: any(x['serial'] == V660 for x in s['sessions']), 60, 'the third device to be listed')
        m.slowest = (0.0, '')
        end = time.monotonic() + 15
        while time.monotonic() < end:
            m.state()
            time.sleep(0.3)
        c.step('Use the other devices while it hangs')
        m.click('toggle', P630)
        m.recording(P630, timeout=20)
        time.sleep(3)
        m.stop_recording(P630)
        c.step('Switch the connection of the device that hangs')
        m.click('switch', V660)
        m.dialog(timeout=30, contains='is not connected over USB')
        m.answer('OK')
        hung.unlink()
        c.note(f'slowest answer while a device hung: {m.slowest[0]:.1f} s')
        c.expect(m.slowest[0] < 3, f'the window froze for {m.slowest[0]:.1f} s')
        m.mirrored(P630, T650, V660, timeout=90)
        c.step('Exit while adb hangs')
        broken.write_text('4')
        time.sleep(1)
        m.exit(90)


IDS = {suite: sorted({i for s in SCENARIOS if s['suite'] == suite for i in s['ids']}) for suite in
       ('sanity', 'regression')}
