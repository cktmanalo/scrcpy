import argparse
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from pathlib import Path

import cases
from lab import Lab
from monitor import IS_WINDOWS, PLATFORM, CaseFailed, Monitor, build_stage, screenshot, tool

PACKAGE_CASES = {'REG-52': 'Windows', 'REG-53': 'Linux', 'REG-54': 'macOS'}
MANUAL_CASES = {'REG-21': ('Windows', 'Needs display scaling and a second monitor; check by hand')}


class Case:
    def __init__(self, test, ids):
        self.test = test
        self.ids = ids
        self.current = 'Start'
        self.notes = []

    def step(self, text):
        self.current = text
        print(f'    {time.strftime("%H:%M:%S")} {text}', flush=True)

    def allow(self, text):
        self.test.allowed.append(text)

    def note(self, text):
        self.notes.append(str(text))

    def expect(self, condition, message):
        if not condition:
            raise CaseFailed(message)


class Test:
    def __init__(self, args, work, stage, has_tray):
        self.args = args
        self.work = work
        self.stage = stage
        self.version = args.version
        self.has_tray = has_tray
        self.results = {}
        self.monitors = []
        self.number = 0
        self.expired = False
        self.allowed = []
        self.scenario = ''

    def lab(self):
        self.number += 1
        return Lab(self.work / f'{self.number}')

    def monitor(self, lab, private_stage=False, **options):
        stage = self.stage
        if private_stage:
            stage = lab.root / 'stage'
            shutil.copytree(self.stage, stage)
        monitor = Monitor(lab, stage, options, lambda: self.expired)
        self.monitors.append(monitor)
        return monitor

    def check_faults(self, marks, output=False):
        faults = [line for m in self.monitors for line in m.faults(marks.get(id(m), 0), output)
                  if not any(text in line for text in self.allowed)]
        if faults:
            raise CaseFailed(f'the monitor logged {len(faults)} error(s): {faults[0][:300]}')

    def report(self, name, result, note='', **details):
        known = self.results.get(name)
        if known and known['result'] == 'Fail':
            return
        if known and result == 'Pass':
            note = '; '.join(x for x in (known['note'], note) if x)
        self.results[name] = dict({'id': name, 'result': result, 'note': note, 'scenario': self.scenario}, **details)

    @contextlib.contextmanager
    def case(self, *ids):
        case = Case(self, ids)
        print(f'  {", ".join(ids)}', flush=True)
        marks = {id(m): m.log_size() for m in self.monitors}
        started = time.monotonic()
        try:
            yield case
            self.check_faults(marks)
        except Exception as error:
            message = str(error) if isinstance(error, (CaseFailed, subprocess.TimeoutExpired)) \
                else f'{type(error).__name__}: {error}'
            if self.expired:
                message = 'the scenario took too long and was stopped; ' + message
            folder = self.args.output / ids[0]
            folder.mkdir(parents=True, exist_ok=True)
            screenshot(folder / 'screen.png')
            monitor = self.monitors[-1] if self.monitors else None
            excerpt = ''
            if monitor:
                excerpt = '\n'.join(monitor.log(marks.get(id(monitor), 0)).splitlines()[-25:])
                self.keep(monitor, folder)
            if not isinstance(error, CaseFailed):
                (folder / 'trace.txt').write_text(traceback.format_exc(), encoding='utf-8')
            for name in ids:
                self.report(name, 'Fail', message, step=case.current, log=excerpt)
            print(f'    FAIL at "{case.current}": {message}', flush=True)
        else:
            for name in ids:
                self.report(name, 'Pass', '; '.join(case.notes))
            print(f'    Pass ({time.monotonic() - started:.0f} s) {"; ".join(case.notes)}', flush=True)

    @staticmethod
    def keep(monitor, folder):
        for name in ('adb.log', 'scrcpy.log', 'unknown.log', 'devices.json', 'monitor-output.txt'):
            with contextlib.suppress(OSError):
                shutil.copyfile(monitor.lab.root / name, folder / name)
        with contextlib.suppress(OSError):
            shutil.copyfile(monitor.log_file, folder / 'scrcpy-monitor.log')
        for path in sorted(monitor.lab.recordings.rglob('*.mp4'))[:8]:
            with contextlib.suppress(OSError):
                if path.stat().st_size < 5 << 20:
                    shutil.copyfile(path, folder / path.name)
        listing = [f'{p.relative_to(monitor.lab.root)}  {p.stat().st_size}'
                   for name in ('recordings', 'logs') for p in (monitor.lab.root / name).rglob('*') if p.is_file()]
        (folder / 'files.txt').write_text('\n'.join(listing), encoding='utf-8')

    def stop(self):
        self.expired = True
        for monitor in self.monitors:
            monitor.close()

    def run(self, item):
        self.scenario = item['function'].__name__
        self.monitors, self.expired, self.allowed = [], False, []
        before = set(self.results)
        started = time.monotonic()
        print(f'{self.scenario}', flush=True)
        watchdog = threading.Timer(item['limit'], self.stop)
        watchdog.start()
        problem = ''
        try:
            item['function'](self)
            if not any(self.results.get(i, {}).get('result') == 'Fail' for i in item['ids']):
                self.check_faults({}, output=True)
        except Exception as error:
            problem = str(error) or type(error).__name__
            print(f'  scenario stopped: {problem}', flush=True)
            if not isinstance(error, CaseFailed):
                traceback.print_exc()
            folder = self.args.output / item['ids'][0]
            folder.mkdir(parents=True, exist_ok=True)
            screenshot(folder / 'screen.png')
            if self.monitors:
                self.keep(self.monitors[-1], folder)
        finally:
            watchdog.cancel()
            unknown = [m.lab.root / 'unknown.log' for m in self.monitors]
            for path in unknown:
                if path.exists():
                    print(f'  adb commands the simulated devices do not know: {path.read_text()[:600]}', flush=True)
            for monitor in self.monitors:
                monitor.close()
                shutil.rmtree(monitor.lab.root, ignore_errors=True)
        wanted = [i for i in item['ids'] if applies(i)]
        ran = set(self.results) - before
        for name in wanted:
            if name not in self.results:
                self.report(name, 'Fail', f'did not run: {problem or "the scenario ended early"}', step='Start')
        if problem and all(self.results[n]['result'] == 'Pass' for n in wanted if n in ran):
            self.report(wanted[-1], 'Pass')
            self.results[wanted[-1]].update(result='Fail', note=f'after the checks: {problem}', step='End')
        print(f'  {time.monotonic() - started:.0f} s', flush=True)


def applies(name):
    return not {'REG-22': PLATFORM != 'macOS', 'REG-23': PLATFORM != 'Linux'}.get(name, False)


@contextlib.contextmanager
def tray(wanted):
    if PLATFORM != 'Linux' or not wanted:
        yield
        return
    process = subprocess.Popen([tool('stalonetray'), '--kludges=force_icons_size', '-i', '24'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    try:
        yield
    finally:
        process.kill()
        process.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--suite', choices=('sanity', 'regression'), required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--version', default='v0.0.0')
    parser.add_argument('--fakes', type=Path)
    parser.add_argument('--output', type=Path, default=Path('results'))
    parser.add_argument('--only', default='')
    parser.add_argument('--shard', default='1/1')
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    root = Path(os.environ.get('MONITOR_WORK') or tempfile.gettempdir()).resolve() / 'mt'
    shutil.rmtree(root, ignore_errors=True)
    stage = build_stage(args.source, root / 'stage', args.version, args.fakes)
    chosen = [s for s in cases.SCENARIOS if s['suite'] == args.suite]
    if args.only:
        names = set(args.only.split(','))
        chosen = [s for s in chosen if names & set(s['ids']) or s['function'].__name__ in names]
    index, count = (int(x) for x in args.shard.split('/'))
    chosen = chosen[index - 1::count]
    test = Test(args, root, stage, True)
    started = time.monotonic()
    suffix = '' if count == 1 else f'-{index}'

    def save():
        results = sorted(test.results.values(), key=lambda r: r['id'])
        (args.output / f'results{suffix}.json').write_text(json.dumps(
            {'platform': PLATFORM, 'suite': args.suite, 'version': args.version, 'results': results,
             'seconds': round(time.monotonic() - started)}, indent=1), encoding='utf-8')
        return results

    for item in chosen:
        test.has_tray = item['tray']
        with tray(item['tray']):
            test.run(item)
        save()
    if args.suite == 'regression' and not args.only and index == 1:
        for name, (platform, note) in MANUAL_CASES.items():
            if platform == PLATFORM:
                test.report(name, 'Manual', note)
    results = save()
    failed = [r for r in results if r['result'] == 'Fail']
    shutil.rmtree(root, ignore_errors=True)
    print(f'\n{PLATFORM} {args.suite}: {len(results) - len(failed)} passed or manual, {len(failed)} failed')
    for result in failed:
        print(f"  {result['id']} at \"{result.get('step', '')}\": {result['note']}")
    raise SystemExit(1 if failed or not results else 0)


if __name__ == '__main__':
    main()
