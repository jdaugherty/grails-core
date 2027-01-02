#!/usr/bin/env python3
#
# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

"""Fork-only tooling for measuring apache/grails-core#17309 (test selection); not part of that pull request.

row:   reads what one shadow run left (the selection, the shadow report, the layout and the JUnit XML reports) and
       writes one row: test classes selected against run, the summed class times of both, the failures inside and
       outside the selection, and for a reverted fix whether its tests were selected.
table: renders the rows of every run as one Markdown table.
merge-index: merges the indexes of shards that ran different test tasks at the same commit into one.
times: the seconds each indexed test class took, from the JUnit XML reports of the indexing run.

The times are the sums of the test classes' own durations from the JUnit XML reports, not wall-clock time: they
leave out Gradle, compilation and JVM start-up, and the forks run in parallel.
"""

import argparse
import glob
import json
import os
import re
import sys
import xml.etree.ElementTree as ElementTree


def outermost(name):
    return name.split('$', 1)[0]


def load(path):
    if path and os.path.isfile(path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    return None


def class_times(root, layout):
    """(task path, outermost test class) to seconds, from the JUnit XML reports of the group's projects."""
    times = {}
    projects = (layout or {}).get('projects', [])
    for project in projects:
        project_dir = os.path.join(root, project['dir'])
        for report in glob.glob(os.path.join(project_dir, 'build', 'test-results', '*', 'TEST-*.xml')):
            task = os.path.basename(os.path.dirname(report))
            task_path = (project['path'] if project['path'] != ':' else '') + ':' + task
            try:
                suite = ElementTree.parse(report).getroot()
            except ElementTree.ParseError:
                continue
            key = (task_path, outermost(suite.get('name', '')))
            times[key] = times.get(key, 0.0) + float(suite.get('time') or 0)
    return times


def fix_tests(path, layout):
    """The runnable test classes declared by the test sources a commit changed, in the projects of the group."""
    if not path or not os.path.isfile(path):
        return []
    dirs = [p['dir'].rstrip('/') + '/' for p in (layout or {}).get('projects', []) if p['path'] != ':' and p['dir'] not in ('', '.')]
    tests = []
    with open(path, encoding='utf-8') as f:
        for source in (line.strip() for line in f):
            match = re.match(r'^.*/src/[^/]+/(?:groovy|java)/(.+)\.(?:groovy|java)$', source)
            if not match or not any(source.startswith(d) for d in dirs):
                continue
            name = match.group(1).replace('/', '.')
            if name.endswith(('Spec', 'Test', 'Tests')):
                tests.append(name)
    return sorted(set(tests))


def row(args):
    selection = load(args.selection) or {}
    shadow = load(args.shadow)
    layout = load(args.layout)
    times = class_times(args.root, layout)
    expected_tasks = [t for t in (args.tasks or '').split() if t]
    expected_tests = fix_tests(args.expected_tests, layout)

    result = {
        'change': args.change,
        'part': args.part,
        'description': args.description,
        'mode': selection.get('mode'),
        'reason': selection.get('reason'),
        'unindexedClasses': selection.get('unindexedClasses') or [],
        'shadowReport': shadow is not None,
    }

    selected_tests = set()
    for tests in (selection.get('tasks') or {}).values():
        selected_tests.update(tests)
    full = selection.get('mode') == 'full'

    run = would_run = 0
    time_all = time_selected = 0.0
    escapes, caught, failed_tests, tasks_run, skipped_tasks = [], [], set(), [], []
    ran_tests = set()
    for task in (shadow or {}).get('tasks', []):
        path = task['taskPath']
        tasks_run.append(path)
        executed = set(task.get('executed') or [])
        outside = set(task.get('outside') or [])
        run += len(executed)
        would_run += len(executed - outside)
        if task.get('narrowed') and not (executed - outside):
            skipped_tasks.append(path)
        for test in executed:
            seconds = times.get((path, test), 0.0)
            time_all += seconds
            if test not in outside:
                time_selected += seconds
        escapes += ['%s %s' % (path, t) for t in task.get('escapes') or []]
        caught += ['%s %s' % (path, t) for t in sorted(set(task.get('failed') or []) - set(task.get('escapes') or []))]
        failed_tests.update(task.get('failed') or [])
        ran_tests.update(executed)

    report_all = report_selected = None
    if shadow is not None and 'executedMillis' in shadow:
        report_all = shadow['executedMillis'] / 1000.0
        report_selected = shadow['wouldRunMillis'] / 1000.0
    result.update({
        'testClassesRun': run,
        'testClassesSelected': would_run,
        # the shadow report's own durations where it has them, else the JUnit XML sums
        'secondsAll': round(report_all if report_all is not None else time_all, 1),
        'secondsSelected': round(report_selected if report_selected is not None else time_selected, 1),
        'secondsFrom': 'shadow report' if report_all is not None else 'JUnit XML',
        'junitSecondsAll': round(time_all, 1),
        'junitSecondsSelected': round(time_selected, 1),
        'failedInside': caught,
        'escapes': escapes,
        'tasksRun': tasks_run,
        'tasksNotRun': [t for t in expected_tasks if t not in tasks_run],
        'tasksSelectionSkips': skipped_tasks,
        'fixTests': [
            {'test': t, 'selected': full or t in selected_tests, 'failed': t in failed_tests, 'ran': t in ran_tests}
            for t in expected_tests
        ],
    })

    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(result, f, indent=2)
    markdown = render([result], detail=True)
    print(markdown)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as f:
            f.write(markdown + '\n')
    if shadow is None:
        print('::error::no shadow report: the shadow run did not get as far as its report', file=sys.stderr)
        return 1
    return 0


def percent(part, whole):
    return '%.0f%%' % (100.0 * part / whole) if whole else '-'


def render(rows, detail=False):
    lines = [
        '| Change | Selection | Test classes selected / run | Class time selected / all (s) | Failed inside | Escapes | Fix\'s tests selected |',
        '|---|---|---|---|---|---|---|',
    ]
    for r in rows:
        fix = r.get('fixTests') or []
        fix_cell = '%d of %d' % (sum(1 for t in fix if t['selected']), len(fix)) if fix else '-'
        if fix:
            fix_cell += ' (%d failed)' % sum(1 for t in fix if t['failed'])
        lines.append('| `%s` | %s | %d / %d (%s) | %.0f / %.0f (%s) | %d | %d | %s |' % (
            r['change'], r.get('mode') or 'none',
            r.get('testClassesSelected', 0), r.get('testClassesRun', 0),
            percent(r.get('testClassesSelected', 0), r.get('testClassesRun', 0)),
            r.get('secondsSelected', 0), r.get('secondsAll', 0),
            percent(r.get('secondsSelected', 0), r.get('secondsAll', 0)),
            len(r.get('failedInside') or []), len(r.get('escapes') or []), fix_cell))
    if detail:
        for r in rows:
            lines.append('')
            lines.append('**%s**: %s' % (r['change'], r.get('description') or ''))
            lines.append('')
            lines.append('- Reason: %s' % (r.get('reason') or '-'))
            if r.get('secondsFrom') == 'shadow report':
                lines.append('- Time from the shadow report: %.1f s selected of %.1f s; the JUnit XML reports of the same run: %.1f s of %.1f s'
                             % (r.get('secondsSelected', 0), r.get('secondsAll', 0), r.get('junitSecondsSelected', 0), r.get('junitSecondsAll', 0)))
            for key, label in (('unindexedClasses', 'Modified classes no indexed test executes'),
                               ('escapes', 'Escapes (failed outside the selection)'),
                               ('failedInside', 'Failed inside the selection'),
                               ('tasksSelectionSkips', 'Tasks the selection would skip'),
                               ('tasksNotRun', 'Test tasks that did not run')):
                values = r.get(key) or []
                if values:
                    lines.append('- %s: %s' % (label, ', '.join('`%s`' % v for v in values)))
            for t in r.get('fixTests') or []:
                outcome = 'failed' if t['failed'] else 'passed' if t.get('ran', True) else 'not run in the shadow run'
                lines.append('- Fix test `%s`: %s, %s' % (t['test'], 'selected' if t['selected'] else '**not selected**', outcome))
            if not r.get('shadowReport'):
                lines.append('- **No shadow report**: the shadow run did not get as far as its report')
    return '\n'.join(lines)


def merge_rows(parts):
    """One row per change from the rows of its shards, which ran different test tasks with the same selection."""
    by_change = {}
    for r in parts:
        merged = by_change.get(r['change'])
        if merged is None:
            by_change[r['change']] = dict(r, parts=[r.get('part')], fixTests=[dict(t) for t in r.get('fixTests') or []])
            continue
        merged['parts'].append(r.get('part'))
        for key in ('testClassesRun', 'testClassesSelected', 'secondsAll', 'secondsSelected', 'junitSecondsAll', 'junitSecondsSelected'):
            merged[key] = round(merged.get(key, 0) + r.get(key, 0), 1)
        for key in ('failedInside', 'escapes', 'tasksRun', 'tasksNotRun', 'tasksSelectionSkips'):
            merged[key] = (merged.get(key) or []) + (r.get(key) or [])
        merged['shadowReport'] = merged.get('shadowReport') and r.get('shadowReport')
        tests = {t['test']: t for t in merged['fixTests']}
        for t in r.get('fixTests') or []:
            if t['test'] in tests:
                for key in ('selected', 'failed', 'ran'):
                    tests[t['test']][key] = tests[t['test']].get(key) or t.get(key)
            else:
                merged['fixTests'].append(dict(t))
    return [by_change[c] for c in sorted(by_change)]


def table(args):
    parts = []
    for path in sorted(glob.glob(os.path.join(args.rows, '**', 'row-*.json'), recursive=True)):
        parts.append(load(path))
    rows = merge_rows(parts)
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(rows, f, indent=2)
    markdown = '## Test selection in shadow mode\n\n' + (args.header + '\n\n' if args.header else '') + render(rows, detail=True)
    print(markdown)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as f:
            f.write(markdown + '\n')
    return 0


def merge_index(args):
    merged = {'version': 1, 'commit': None, 'built': None, 'tests': {}, 'classes': {}, 'startupTests': [], 'sources': {},
              'unrecordable': {}}
    startup = set()
    lines = ['## Test index', '', '| Shard | Test classes | Classes | Startup tests | Source files | Unrecordable source files |',
             '|---|---|---|---|---|---|']
    for path in sorted(args.shards):
        index = load(path)
        if merged['commit'] not in (None, index['commit']):
            raise SystemExit('%s was built from %s, not %s' % (path, index['commit'], merged['commit']))
        merged['commit'] = index['commit']
        merged['built'] = max(filter(None, [merged['built'], index.get('built')]))
        for test, tasks in index['tests'].items():
            merged['tests'][test] = sorted(set(merged['tests'].get(test, [])) | set(tasks))
        for name, tests in index['classes'].items():
            merged['classes'][name] = sorted(set(merged['classes'].get(name, [])) | set(tests))
        startup.update(index.get('startupTests') or [])
        for key in ('sources', 'unrecordable'):
            for source, declared in (index.get(key) or {}).items():
                merged[key][source] = sorted(set(merged[key].get(source, [])) | set(declared))
        lines.append('| `%s` | %d | %d | %d | %d | %d |' % (os.path.relpath(path), len(index['tests']), len(index['classes']),
                                                          len(index.get('startupTests') or []), len(index.get('sources') or {}),
                                                          len(index.get('unrecordable') or {})))
    merged['startupTests'] = sorted(startup)
    tasks = sorted({task for tasks in merged['tests'].values() for task in tasks})
    # a shard lists as unrecordable a class no test of its own executed; a test of another shard may have
    recorded = set(merged['classes']) | set(merged['tests'])
    # as the index builder and TestIndex.merge do: a class whose outer class a test executed was recorded
    merged['unrecordable'] = {source: [c for c in declared if outermost(c) not in recorded]
                              for source, declared in merged['unrecordable'].items()}
    merged['unrecordable'] = {source: declared for source, declared in merged['unrecordable'].items() if declared}
    for key in ('sources', 'unrecordable'):
        if not merged[key]:
            del merged[key]  # an index of a plugin version without the key
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(merged, f)
    lines.append('| merged | %d | %d | %d | %d | %d |' % (len(merged['tests']), len(merged['classes']), len(merged['startupTests']),
                                                       len(merged.get('sources') or {}), len(merged.get('unrecordable') or {})))
    lines += suite_lines(args.shards)
    lines += ['', '- Commit: `%s`' % merged['commit'], '- Test tasks: %d' % len(tasks),
              '', '<details><summary>Test tasks</summary>', '', ' '.join('`%s`' % t for t in tasks), '', '</details>']
    markdown = '\n'.join(lines)
    print(markdown)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as f:
            f.write(markdown + '\n')
    return 0


def suite_lines(shards):
    """Per suite: its shards (directories test-index-<suite>-<shard>), test tasks, test classes, classes, class time and
    how long its indexing runs took, from the index, test-times.json and test-index-timing.json of each shard."""
    suites = {}
    for path in shards:
        directory = os.path.dirname(path)
        suite = re.sub(r'^test-index-', '', os.path.basename(directory)).rsplit('-', 1)[0]
        index = load(path)
        entry = suites.setdefault(suite, {'shards': 0, 'tasks': set(), 'tests': set(), 'classes': set(), 'seconds': 0.0, 'minutes': []})
        entry['shards'] += 1
        entry['tasks'].update(t for ts in index['tests'].values() for t in ts)
        entry['tests'].update((test, t) for test, ts in index['tests'].items() for t in ts)
        entry['classes'].update(index['classes'])
        entry['seconds'] += sum((load(os.path.join(directory, 'test-times.json')) or {}).values())
        timing = load(os.path.join(directory, 'test-index-timing.json')) or {}
        if timing.get('seconds') is not None:
            entry['minutes'].append(timing['seconds'] / 60.0)
    if len(suites) < 2 and not any(e['minutes'] for e in suites.values()):
        return []
    lines = ['', '| Suite | Shards | Test tasks | Test classes | Classes they execute | Class time (s) | Indexing run per shard (min) |',
             '|---|---|---|---|---|---|---|']
    for suite, e in sorted(suites.items()):
        minutes = ', '.join('%.0f' % m for m in sorted(e['minutes'])) or '-'
        lines.append('| %s | %d | %d | %d | %d | %.0f | %s |' % (suite, e['shards'], len(e['tasks']), len(e['tests']),
                                                             len(e['classes']), e['seconds'], minutes))
    return lines


def times(args):
    """'<task path> <test class>' to seconds, for the test classes of the index; the task is matched by its name."""
    index = load(args.index)
    result = {}
    for report in glob.glob(os.path.join(args.root, '**', 'build', 'test-results', '*', 'TEST-*.xml'), recursive=True):
        task = os.path.basename(os.path.dirname(report))
        try:
            suite = ElementTree.parse(report).getroot()
        except ElementTree.ParseError:
            continue
        test = outermost(suite.get('name', ''))
        paths = [p for p in index['tests'].get(test, []) if p.rsplit(':', 1)[-1] == task]
        if len(paths) == 1:
            key = '%s %s' % (paths[0], test)
            result[key] = round(result.get(key, 0.0) + float(suite.get('time') or 0), 3)
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(result, f, indent=1, sort_keys=True)
    print('%d test classes with a time, %.0f s in all' % (len(result), sum(result.values())))
    return 0


def merge_times(args):
    merged = {}
    for path in args.files:
        merged.update(load(path) or {})
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(merged, f, indent=1, sort_keys=True)
    print('%d test classes with a time, %.0f s in all' % (len(merged), sum(merged.values())))
    return 0


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    r = commands.add_parser('row')
    r.add_argument('--change', required=True)
    r.add_argument('--part', default='')
    r.add_argument('--description', default='')
    r.add_argument('--selection', default='build/test-selection.json')
    r.add_argument('--shadow', default='build/test-selection-shadow.json')
    r.add_argument('--layout', default='build/test-selection-layout.json')
    r.add_argument('--root', default='.')
    r.add_argument('--tasks', default='')
    r.add_argument('--expected-tests')
    r.add_argument('--out', required=True)
    t = commands.add_parser('table')
    t.add_argument('--rows', required=True)
    t.add_argument('--out', default='shadow-rows.json')
    t.add_argument('--header', default='')
    m = commands.add_parser('merge-index')
    m.add_argument('--out', required=True)
    m.add_argument('shards', nargs='+')
    ti = commands.add_parser('times')
    ti.add_argument('--index', required=True)
    ti.add_argument('--root', default='.')
    ti.add_argument('--out', required=True)
    mt = commands.add_parser('merge-times')
    mt.add_argument('--out', required=True)
    mt.add_argument('files', nargs='+')
    args = parser.parse_args()
    return {'row': row, 'table': table, 'merge-index': merge_index, 'times': times, 'merge-times': merge_times}[args.command](args)


if __name__ == '__main__':
    sys.exit(main())
