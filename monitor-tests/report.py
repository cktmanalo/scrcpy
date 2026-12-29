import argparse
import json
import os
import time
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment

HERE = Path(__file__).resolve().parent
COLUMNS = {'Windows': 9, 'macOS': 10, 'Linux': 11}
SUITES = {'SAN': 'Sanity', 'REG': 'Regression', 'REL': 'Release'}
RELEASE_CHECKS = {
    'REL-01': ('Upgrade', 'Start with settings, Wi-Fi devices and recordings of an older version, then with damaged settings files.',
               'Settings and recordings are kept. Damaged files do not stop the monitor.'),
    'REL-02': ('Performance', 'Mirror six devices, then start and stop everything repeatedly.',
               'The window stays responsive. Processor and memory use stay low.'),
    'REL-03': ('adb trouble', 'adb fails, then hangs, then the monitor exits while adb hangs.',
               'The monitor recovers and exits.'),
}
SIMULATED = 'Simulated devices'


def load(folder):
    results, steps = {}, []
    for path in sorted(Path(folder).rglob('results*.json')):
        data = json.loads(path.read_text(encoding='utf-8'))
        platform = data['platform']
        steps += [dict(step, platform=platform) for step in data.get('steps', [])]
        for item in data['results']:
            item = dict(item, suite=data['suite'])
            key = platform, item['id']
            known = results.get(key)
            if known and known['result'] == 'Fail':
                continue
            if known and item['result'] == known['result']:
                item['note'] = '; '.join(n for n in (known['note'], item['note']) if n)
                if 'smoke' not in (known['suite'], item['suite']):
                    item['suite'] = known['suite']
            results[key] = item
    return results, steps


def cell_text(text):
    return text.replace('|', '\\|').replace('\r', '').replace('\n', '<br>')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('results', type=Path)
    parser.add_argument('--output', type=Path, default=Path('report'))
    parser.add_argument('--version', default='')
    parser.add_argument('--commit', default='')
    parser.add_argument('--branch', default='')
    parser.add_argument('--jobs', default='{}')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    results, steps = load(args.results)
    needs = json.loads(args.jobs)
    jobs = {name: job['result'] for name, job in needs.items()}
    started = {name: job['outputs'].get('started') for name, job in needs.items()}
    for name in sorted(n for n in jobs if '-retry' in n):
        first = name.split('-retry')[0]
        result = jobs.pop(name)
        if result != 'skipped' and not started[first]:
            jobs[first] = result
            started[first] = started[name]
    known = {(p, item['id']): item['issue'] for item in json.loads((HERE / 'known-issues.json').read_text(encoding='utf-8'))
             for p in item.get('platforms', COLUMNS)}
    run_url = '{GITHUB_SERVER_URL}/{GITHUB_REPOSITORY}/actions/runs/{GITHUB_RUN_ID}'.format_map(os.environ) \
        if os.environ.get('GITHUB_RUN_ID') else ''

    book = openpyxl.load_workbook(HERE / 'test-cases.xlsx')
    sheet = book['Test Cases']
    release = book.copy_worksheet(sheet)
    release.title = 'Release Checks'
    release.delete_rows(len(RELEASE_CHECKS) + 2, release.max_row)
    release.auto_filter.ref = None
    release.freeze_panes = 'C2'
    for column, size in sheet.column_dimensions.items():
        release.column_dimensions[column].width = size.width
    for row, (name, (area, action, expected)) in enumerate(RELEASE_CHECKS.items(), 2):
        for column, value in enumerate((name, 'Release', area, 'All', 'Critical', '', action, expected, None, None, None, None), 1):
            release.cell(row, column).value = value

    failures, manual, counts = [], [], {}
    for target in (sheet, release):
        for row in range(2, target.max_row + 1):
            name = target.cell(row, 1).value
            notes = []
            for platform, column in COLUMNS.items():
                cell = target.cell(row, column)
                if cell.value == 'N/A':
                    continue
                item = results.get((platform, name)) or {'result': 'Fail', 'suite': '', 'step': 'Start',
                                                         'note': 'did not run; see the job of this system'}
                suite = SUITES[name.split('-')[0]]
                count = counts.setdefault((suite, platform), {'Pass': 0, 'Fail': 0, 'Manual': 0})
                count[item['result']] += 1
                note = item['note']
                if item['result'] == 'Manual':
                    manual.append((name, platform, target.cell(row, 3).value, note))
                    notes.append(f'{platform}: check by hand. {note}')
                    continue
                cell.value = item['result']
                if item['result'] == 'Fail':
                    issue = known.get((platform, name))
                    failures.append({'id': name, 'platform': platform, 'area': target.cell(row, 3).value, 'known': issue,
                                     'step': item.get('step') or '', 'expected': target.cell(row, 8).value,
                                     'actual': note, 'log': item.get('log') or ''})
                    note = f'step "{item.get("step") or "Start"}": {note}' + (f' (known issue: {issue})' if issue else '')
                elif item['suite'] in ('sanity', 'regression'):
                    note = '; '.join(n for n in (SIMULATED, note) if n)
                notes.append(f'{platform}: {note}')
            cell = target.cell(row, 12)
            cell.value = '\n'.join(notes)[:32000] or None
            cell.alignment = Alignment(wrap_text=True, vertical='top')

    broken = [f'{name}: {result}' for name, result in jobs.items() if result not in ('success', 'skipped')]
    unproven = [f'{name}: {result}' for name, result in jobs.items() if result == 'skipped']
    passed = not failures and not broken and not unproven

    checks = book['Automated Checks']
    for name, result in jobs.items():
        checks.append([name, 'Pipeline job', 'Pass' if result == 'success' else 'Fail', result])
    for step in steps:
        checks.append([step['name'], f"Smoke test ({step['platform']})", 'Pass' if step['ok'] else 'Fail', step['note']])

    summary = book['Summary']
    for cell, value in {'B3': args.version, 'B4': args.branch, 'B5': args.commit, 'B6': 'Monitor release tests pipeline',
                        'B7': time.strftime('%Y-%m-%d'), 'B8': 'GitHub runner windows-latest',
                        'B9': 'GitHub runners with macOS 15 or 26, Apple silicon or Intel', 'B10': 'GitHub runner ubuntu-22.04, openbox, X11',
                        'B11': 'Simulated P630, T650p and V660p', 'A13': run_url,
                        'B22': 'Go, after the manual checks' if passed else 'No-go'}.items():
        summary[cell] = value
    book.save(args.output / 'Scrcpy-Monitor-Test-Results.xlsx')

    lines = [f'# {"All automated checks passed" if passed else "Do not release"}', '',
             f'Monitor **{args.version}** (`{args.commit[:10]}`{", " + args.branch if args.branch else ""})', '',
             '| Suite | ' + ' | '.join(COLUMNS) + ' |', '|---|' + '---|' * len(COLUMNS)]
    for suite in SUITES.values():
        cells = []
        for platform in COLUMNS:
            count = counts.get((suite, platform), {'Pass': 0, 'Fail': 0, 'Manual': 0})
            cells.append(f"{count['Pass']} passed" + (f", **{count['Fail']} failed**" if count['Fail'] else '')
                         + (f", {count['Manual']} by hand" if count['Manual'] else ''))
        lines.append(f'| {suite} | ' + ' | '.join(cells) + ' |')
    smoke = []
    for platform in COLUMNS:
        mine = [s for s in steps if s['platform'] == platform]
        bad = sum(not s['ok'] for s in mine)
        smoke.append((f'{len(mine) - bad} passed' + (f', **{bad} failed**' if bad else '')) if mine else '**did not run**')
    lines += ['| Smoke (built package) | ' + ' | '.join(smoke) + ' |', '']
    if broken or unproven:
        lines += ['**Jobs that did not succeed:** ' + ', '.join(broken + unproven), '']
    for title, group in (('New failures', [f for f in failures if not f['known']]),
                         ('Known issues that still fail', [f for f in failures if f['known']])):
        if not group:
            continue
        lines += [f'## {title}', '', '| Case | System | Area | Step | Expected | Actual |', '|---|---|---|---|---|---|']
        lines += [f"| {f['id']} | {f['platform']} | {f['area']} | {cell_text(f['step'])} | {cell_text(f['expected'])} | "
                  f"{cell_text(f['actual'][:600])}{cell_text(' (' + f['known'] + ')') if f['known'] else ''} |" for f in group]
        lines.append('')
        for f in group:
            if f['log']:
                lines += [f"<details><summary>{f['id']} {f['platform']}: monitor log</summary>", '', '```text',
                          f['log'][-4000:].replace('```', "'''"), '```', '</details>', '']
    if manual:
        lines += ['## Check by hand before the release', ''] + [f'- {i} ({p}, {a}): {n}' for i, p, a, n in manual] + ['']
    lines += ['Sanity and regression cases use simulated devices. Screenshots, logs and videos of failed cases are in the '
              '`results-*` artifacts; the filled-in workbook is in `test-report`.']
    text = '\n'.join(lines)
    (args.output / 'summary.md').write_text(text, encoding='utf-8')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as file:
            file.write(text[:1000000] + '\n')
    for f in failures:
        print(f"::error title={f['id']} {f['platform']}::" + f"{f['step']}: {f['actual']}".replace('%', '%25').replace('\n', '%0A'))
    print(f'{len(failures)} failed cases; {len(broken) + len(unproven)} jobs did not succeed')
    raise SystemExit(0 if passed else 1)


if __name__ == '__main__':
    main()
