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

Selections for real changes, without running a test: selecting needs only the index.

savings: for each of the last commits of a branch (first parent), the selection for what it changed, given to
         selectTests as a list of changed files. Says how often the selection would be selective, and what share of
         the indexed test classes it would run.
fixes:   for each recent fix whose main-source part can be undone at HEAD, and whose tests are in the indexed
         projects, undoes that part in the working tree, selects against HEAD, and checks that the fix's own tests
         are selected: they are the tests that fail without the fix.

Every selection runs `./gradlew <gradle arguments> selectTests ...` with the same arguments, so the configuration
cache is reused from the second on.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys

SELECTION = 'build/test-selection.json'
LAYOUT = 'build/test-selection-layout.json'
TEST_SUFFIXES = ('Spec', 'Test', 'Tests')


def git(*args, check=True, stdin=None):
    return subprocess.run(['git', *args], check=check, capture_output=True, text=True, input=stdin).stdout


def load(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def select(gradle_args, extra):
    # one summary per selection would outgrow the job summary; this script writes its own
    command = ['./gradlew', *shlex.split(gradle_args), 'selectTests', '--quiet', '-Pgrails.test.githubActions=false', *extra]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not os.path.isfile(SELECTION):
        sys.stderr.write(result.stdout[-4000:] + result.stderr[-4000:])
        raise RuntimeError('selectTests failed: %s' % ' '.join(command))
    selection = load(SELECTION)
    os.remove(SELECTION)
    return selection


def selected_count(selection):
    return sum(len(tests) for tests in (selection.get('tasks') or {}).values())


def index_total(index):
    return sum(len(tasks) for tasks in index['tests'].values())


def load_times(path):
    """'<task path> <test class>' to the seconds the class took in the indexing run, from its JUnit XML report."""
    return load(path) if path and os.path.isfile(path) else {}


def selected_seconds(selection, times, total_seconds):
    if selection.get('mode') != 'selected':
        return total_seconds
    return sum(times.get('%s %s' % (task, test), 0.0) for task, tests in (selection.get('tasks') or {}).items() for test in tests)


def indexed_dirs(index, layout):
    """Directories of the projects whose tests the index holds; a project without test sources counts too."""
    indexed_projects = {task.rsplit(':', 1)[0] or ':' for tasks in index['tests'].values() for task in tasks}
    dirs = []
    for project in layout.get('projects', []):
        if project['path'] == ':':
            continue
        has_tests = any(task.get('sourceDirs') for task in project.get('testTasks', []))
        if project['path'] in indexed_projects or not has_tests:
            dirs.append(project['dir'].rstrip('/') + '/')
    return dirs


def category(selection, total):
    reason = selection.get('reason') or ''
    if selection.get('mode') == 'selected':
        return 'selective'
    for key, label in (('no relevant changes', 'full: only ignorable files (documentation and the like)'),
                       ('build, configuration or resources changed', 'full: build, configuration or resource file'),
                       ('no rule maps', 'full: a file no rule maps (outside the indexed projects, or no rule)'),
                       ('coverage cannot record', 'full: a class coverage cannot record (no code, or constants)'),
                       ('missing from the index', 'full: more modified classes missing from the index than unindexedLimit'),
                       ('adds classes no test is known to reach', 'full: added classes that select no test'),
                       ('interceptor', 'full: an added interceptor'),
                       ('not an ancestor', 'full: index not an ancestor'),
                       ('selection failed', 'full: selection failed')):
        if key in reason:
            return label
    return 'full: ' + reason[:60]


def savings(args):
    index = load(args.stats_index or args.index)
    total = index_total(index)
    times = load_times(args.times)
    total_seconds = sum(times.values())
    commits = git('rev-list', '--first-parent', '-n', str(args.commits), args.ref).split()
    changed_file = os.path.abspath('build/shadow/changed.txt')
    rows = []
    layout = None
    for commit in commits:
        parents = git('rev-list', '--parents', '-n', '1', commit).split()[1:]
        if not parents:
            continue
        diff = git('diff', '--name-status', '-M', parents[0], commit)
        with open(changed_file, 'w', encoding='utf-8') as f:
            f.write(diff)
        selection = select(args.gradle_args, ['-Pgrails.test.index.file=' + args.index, '-Pgrails.test.changedFiles=' + changed_file])
        if layout is None and os.path.isfile(LAYOUT):
            layout = load(LAYOUT)
        files = [line.split('\t')[-1] for line in diff.splitlines() if line.strip()]
        rows.append({
            'commit': commit[:11],
            'subject': git('log', '-1', '--format=%s', commit).strip(),
            'files': files,
            'mode': selection.get('mode'),
            'category': category(selection, total),
            'reason': selection.get('reason'),
            'selected': selected_count(selection) if selection.get('mode') == 'selected' else total,
            'seconds': round(selected_seconds(selection, times, total_seconds), 1),
            'tasks': selection.get('tasks') if selection.get('mode') == 'selected' else None,
            'unindexedClasses': selection.get('unindexedClasses') or [],
        })
        print('%s %-9s %5d/%d %s' % (commit[:11], selection.get('mode'), rows[-1]['selected'], total, rows[-1]['category']), flush=True)

    dirs = indexed_dirs(index, layout or {})
    for r in rows:
        relevant = [f for f in r['files'] if not ignorable(f)]
        r['insideIndex'] = bool(relevant) and all(any(f.startswith(d) for d in dirs) for f in relevant)

    result = {'ref': args.ref, 'indexCommit': index.get('commit'), 'indexedTestClasses': total,
              'indexedSeconds': round(total_seconds, 1), 'commits': rows}
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(result, f, indent=2)
    write_summary(render_savings(result))
    return 0


def ignorable(path):
    return (path.startswith(('docs/', '.github/', '.idea/', '.vscode/', 'grails-doc/'))
            or re.search(r'\.(md|adoc|txt|png|jpg|jpeg|gif|svg|ico|pdf)$', path) is not None)


def render_savings(result):
    rows = result['commits']
    total = result['indexedTestClasses']
    lines = ['## Selections for the last %d commits of `%s`' % (len(rows), result['ref']), '',
             'Index built from `%s`, %d test classes (counted once per task). A commit is its diff from its first parent, '
             'as a push or a merged pull request brings it in. "Inside the index" means every changed file that is not '
             'documentation is in a project whose tests the index holds (or that has no tests of its own).' % (
                 (result.get('indexCommit') or '')[:11], total), '']
    seconds = result.get('indexedSeconds') or 0
    if seconds:
        lines.insert(-1, 'The indexed test classes took %.0f s in the indexing run, summed over the classes (JUnit reports, '
                         'under the JaCoCo agent, not wall-clock).' % seconds)
    categories = {}
    for r in rows:
        categories.setdefault(r['category'], []).append(r)

    def shares(members):
        classes = sum(r['selected'] for r in members) / (len(members) * total) if total and members else 0
        time = sum(r.get('seconds', 0) for r in members) / (len(members) * seconds) if seconds and members else 0
        return classes, time

    lines += ['| Outcome | Commits | Inside the index | Test classes run, mean share | Class time run, mean share |', '|---|---|---|---|---|']
    for name, members in sorted(categories.items(), key=lambda item: -len(item[1])):
        classes, time = shares(members)
        lines.append('| %s | %d | %d | %.0f%% | %s |' % (name, len(members), sum(1 for r in members if r['insideIndex']),
                                                         100 * classes, '%.0f%%' % (100 * time) if seconds else '-'))
    inside = [r for r in rows if r['insideIndex']]
    selective = [r for r in rows if r['mode'] == 'selected']
    lines.append('')
    for label, members in (('all %d commits' % len(rows), rows), ('the %d selective commits' % len(selective), selective),
                           ('the %d commits inside the index' % len(inside), inside)):
        if members:
            classes, time = shares(members)
            lines.append('- Over %s: %.0f%% of the indexed test classes would run on average%s.' % (
                label, 100 * classes, ', %.0f%% of their class time' % (100 * time) if seconds else ''))
    lines += ['', '<details><summary>Every commit</summary>', '', '| Commit | Subject | Files | Inside the index | Outcome | Test classes | Class time (s) |', '|---|---|---|---|---|---|---|']
    for r in rows:
        lines.append('| `%s` | %s | %d | %s | %s | %d | %.0f |' % (r['commit'], r['subject'].replace('|', '\\|')[:80], len(r['files']),
                                                                 'yes' if r['insideIndex'] else 'no', r['category'], r['selected'],
                                                                 r.get('seconds', 0)))
    lines += ['', '</details>']
    return '\n'.join(lines)


def fix_candidates(base, count, dirs):
    """Recent non-merge commits below `base` that change main sources only in the indexed projects and add or change tests there."""
    candidates = []
    for commit in git('rev-list', '--no-merges', '-n', str(count), base).split():
        names = git('diff', '--name-only', commit + '^', commit).split('\n')
        main = [n for n in names if '/src/main/' in n]
        # the test sources it added or changed that are still there at HEAD, the tests that fail without the fix
        changed = git('diff', '--name-only', '--diff-filter=AM', commit + '^', commit).split('\n')
        tests = [n for n in changed if re.search(r'/src/(test|integration-test)/(groovy|java)/.+\.(groovy|java)$', n)
                 and os.path.isfile(n)]
        if not main or not tests:
            continue
        if not all(any(n.startswith(d) for d in dirs) for n in main):
            continue
        # (test class, its source file): two projects can have a test class of the same name
        fix_tests = sorted({(re.sub(r'^.*/src/[^/]+/(groovy|java)/', '', t).rsplit('.', 1)[0].replace('/', '.'), t)
                            for t in tests if any(t.startswith(d) for d in dirs)})
        fix_tests = [(name, source) for name, source in fix_tests if name.endswith(TEST_SUFFIXES)]
        if fix_tests:
            candidates.append((commit, fix_tests))
    return candidates


def fixes(args):
    index = load(args.stats_index or args.index)
    total = index_total(index)
    times = load_times(args.times)
    total_seconds = sum(times.values())
    # the layout of the group, for the indexed projects' directories
    select(args.gradle_args, ['-Pgrails.test.index.file=' + args.index, '-Pgrails.test.base=HEAD'])
    layout = load(LAYOUT)
    dirs = indexed_dirs(index, layout)

    def test_tasks(source):
        return [task['path'] for project in layout.get('projects', []) for task in project.get('testTasks', [])
                if any(source.startswith(d.rstrip('/') + '/') for d in task.get('sourceDirs', []))]

    def is_selected(selection, name, source):
        # in a task that runs the file's source directory; by name alone when no task of the layout runs it
        tasks = test_tasks(source)
        chosen = selection.get('tasks') or {}
        return any(name in chosen.get(task, []) for task in tasks) if tasks else any(name in t for t in chosen.values())
    tree = git('status', '--porcelain', '--untracked-files=no')
    rows = []
    for commit, fix_tests in fix_candidates(args.base, args.commits, dirs):
        patch = git('diff', commit + '^', commit, '--', ':(glob)**/src/main/**')
        if subprocess.run(['git', 'apply', '-R', '--check'], input=patch, text=True, capture_output=True).returncode != 0:
            continue
        git('apply', '-R', stdin=patch)
        try:
            selection = select(args.gradle_args, ['-Pgrails.test.index.file=' + args.index, '-Pgrails.test.base=HEAD'])
        finally:
            git('apply', stdin=patch)
        if git('status', '--porcelain', '--untracked-files=no') != tree:
            raise RuntimeError('the working tree is not clean after restoring %s' % commit)
        selected = set()
        for tests in (selection.get('tasks') or {}).values():
            selected.update(tests)
        full = selection.get('mode') == 'full'
        rows.append({
            'commit': commit[:11],
            'subject': git('log', '-1', '--format=%s', commit).strip(),
            'mode': selection.get('mode'),
            'category': category(selection, total),
            'selected': selected_count(selection) if not full else total,
            'seconds': round(selected_seconds(selection, times, total_seconds), 1),
            'fixTests': {'%s (%s)' % (name, source.split('/src/')[0]) if sum(1 for n, _ in fix_tests if n == name) > 1 else name:
                         full or is_selected(selection, name, source) for name, source in fix_tests},
            'tasks': selection.get('tasks') if not full else None,
            'unindexedClasses': selection.get('unindexedClasses') or [],
        })
        r = rows[-1]
        print('%s %-9s %5d/%d fix tests selected %d of %d' % (r['commit'], r['mode'], r['selected'], total,
                                                           sum(r['fixTests'].values()), len(r['fixTests'])), flush=True)
        if len(rows) >= args.limit:
            break
    result = {'base': args.base, 'indexCommit': index.get('commit'), 'indexedTestClasses': total,
              'indexedSeconds': round(total_seconds, 1), 'fixes': rows}
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(result, f, indent=2)
    write_summary(render_fixes(result))
    return 0


def render_fixes(result):
    rows = result['fixes']
    total = result['indexedTestClasses']
    missed = [(r, t) for r in rows for t, ok in r['fixTests'].items() if not ok]
    selective = [r for r in rows if r['mode'] == 'selected']
    lines = ['## Undone fixes: are their tests selected?', '',
             'Recent fixes below `%s` whose main-source part undoes cleanly at HEAD and whose tests are in the indexed '
             'projects. Each is undone in the working tree, with its tests left in place, and selected against HEAD. '
             'The fix\'s tests are the test classes it added or changed.' % result['base'][:11], '',
             '- Fixes: %d; selective: %d; full: %d' % (len(rows), len(selective), len(rows) - len(selective)),
             '- Fix tests selected: %d of %d; not selected: %d, in %d fixes' % (
                 sum(sum(r['fixTests'].values()) for r in rows), sum(len(r['fixTests']) for r in rows),
                 len(missed), len({r['commit'] for r, _ in missed}))]
    if selective:
        seconds = result.get('indexedSeconds') or 0
        lines.append('- Selective fixes run %.0f%% of the %d indexed test classes on average%s' % (
            100.0 * sum(r['selected'] for r in selective) / (len(selective) * total), total,
            ', %.0f%% of their class time' % (100.0 * sum(r.get('seconds', 0) for r in selective) / (len(selective) * seconds)) if seconds else ''))
    lines += ['', '| Commit | Subject | Outcome | Test classes | Fix tests selected | Not selected |', '|---|---|---|---|---|---|']
    for r in rows:
        not_selected = [t.rsplit('.', 1)[-1] for t, ok in r['fixTests'].items() if not ok]
        lines.append('| `%s` | %s | %s | %d | %d of %d | %s |' % (
            r['commit'], r['subject'].replace('|', '\\|')[:70], r['category'], r['selected'],
            sum(r['fixTests'].values()), len(r['fixTests']), ', '.join(not_selected) or '-'))
    return '\n'.join(lines)


def write_summary(markdown):
    print(markdown)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as f:
            f.write(markdown + '\n\n')


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    s = commands.add_parser('savings')
    s.add_argument('--stats-index', help='the index file the statistics read, when --index names a directory of shards')
    s.add_argument('--index', required=True)
    s.add_argument('--ref', required=True)
    s.add_argument('--commits', type=int, default=50)
    s.add_argument('--gradle-args', default='')
    s.add_argument('--times')
    s.add_argument('--out', required=True)
    f = commands.add_parser('fixes')
    f.add_argument('--stats-index', help='the index file the statistics read, when --index names a directory of shards')
    f.add_argument('--index', required=True)
    f.add_argument('--base', required=True)
    f.add_argument('--commits', type=int, default=400, help='how many commits below the base to look through')
    f.add_argument('--limit', type=int, default=40, help='how many fixes to select for')
    f.add_argument('--gradle-args', default='')
    f.add_argument('--times')
    f.add_argument('--out', required=True)
    args = parser.parse_args()
    os.makedirs('build/shadow', exist_ok=True)
    return savings(args) if args.command == 'savings' else fixes(args)


if __name__ == '__main__':
    sys.exit(main())
