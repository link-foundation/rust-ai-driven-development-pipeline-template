#!/usr/bin/env python3
"""Offline regressions for issue #226: jobs GitHub never handed to a runner.

A fake `gh` (selected through GH_BIN) serves recorded-shape API responses, so
neither the rerun decision nor the status-gate report needs network access.
The fixtures mirror run 40954664492 (Desktop Release, "Build macos-arm64":
cancelled, no steps, empty runner_name, "not acquired" annotation).
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'unacquired-jobs.py'
GATE = ROOT / 'scripts' / 'check-pipeline-status.sh'
WORKFLOW = ROOT / '.github' / 'workflows' / 'rerun-infrastructure-failures.yml'
REPO = 'owner/repo'
RUN_ID = 40954664492
NOT_ACQUIRED = 'The job was not acquired by Runner of type hosted even after multiple attempts'

FAKE_GH = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    state = json.load(open(os.environ['FAKE_GH_STATE']))
    with open(os.environ['FAKE_GH_LOG'], 'a') as log:
        log.write(json.dumps(sys.argv[1:]) + '\\n')
    args = sys.argv[1:]
    if args[:2] == ['run', 'rerun']:
        if state.get('ambiguous'):
            state['current'] = {'run_attempt': 2}
            json.dump(state, open(os.environ['FAKE_GH_STATE'], 'w'))
            sys.stderr.write('HTTP 502')
            sys.exit(1)
        sys.exit(state.get('rerun_exit', 0))
    path = next(a for a in args[1:] if a.startswith('repos/'))
    if state.get('api_fails'):
        sys.stderr.write('HTTP 403: Resource not accessible by integration\\n'); sys.exit(1)
    run = {'id': %d, 'workflow_id': 7, 'head_branch': 'main', 'event': 'push',
           'head_sha': 'a' * 40, 'status': 'completed', 'conclusion': 'failure',
           'run_attempt': 1, **state.get('current', {})}
    if '/attempts/' in path:
        out = state.get('job_pages', [{'jobs': state['jobs'], 'total_count': len(state['jobs'])}])
    elif path.startswith('repos/owner/repo/check-runs/'):
        annotations = state['annotations'].get(path.split('/')[4], [])
        page_size = 100 if '?per_page=100' in path else 30
        pages = [annotations[i:i + page_size] for i in range(0, len(annotations), page_size)] or [[]]
        if '--paginate' in args:
            if '--slurp' not in args:
                for page in pages:
                    print(json.dumps(page))
                sys.exit(0)
            out = state.get('annotation_pages', pages)
        else:
            out = [pages[0]] if '--slurp' in args else pages[0]
    elif '/actions/workflows/' in path:
        out = {'workflow_runs': [{**run, 'id': state.get('newest_run', %d)}]}
    else:
        out = run
    print(json.dumps(out))
    ''' % (RUN_ID, RUN_ID))


def job(job_id, name, conclusion, steps=0, runner=''):
    return {'id': job_id, 'name': name, 'conclusion': conclusion, 'runner_name': runner,
            'steps': [{'name': f'step {i}'} for i in range(steps)]}


UNACQUIRED = job(1, 'Build macos-arm64', 'cancelled')
REAL_FAILURE = job(2, 'Build linux-x64', 'failure', steps=5, runner='GitHub Actions 3')
SUPERSEDED_QUEUED = job(3, 'Build windows-x64', 'cancelled')
SUCCESS = job(4, 'Resolve', 'success', steps=3, runner='GitHub Actions 1')


class GitHubCliRetries(unittest.TestCase):
    def test_retry_policy_distinguishes_reads_reruns_and_other_writes(self):
        spec = importlib.util.spec_from_file_location('github_cli_retry', SCRIPT.with_name('github_cli_retry.py'))
        retry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(retry)
        scenarios = [
            (('api', 'repos/o/r'), 'HTTP 502', 4),
            (('api', '--method', 'GET', 'repos/o/r', '-f', 'status=success'), 'HTTP 429', 4),
            (('run', 'view'), 'unexpected end of JSON input', 4),
            (('run', 'list'), 'connection reset by peer', 4),
            (('release', 'view'), 'operation timed out', 4),
            (('api', 'repos/o/r'), 'HTTP 403', 1),
            (('run', 'rerun', '1'), 'HTTP 502', 4),
            (('run', 'rerun', '1'), 'connection reset by peer', 4),
            (('run', 'rerun', '1'), 'unexpected end of JSON input', 1),
            (('run', 'rerun', '1'), 'HTTP 429', 1),
            (('api', 'repos/o/r', '-f', 'state=open'), 'HTTP 502', 1),
            (('api', '--method=POST', 'repos/o/r'), 'HTTP 502', 1),
        ]
        for args, stderr, attempts in scenarios:
            with self.subTest(args=args, stderr=stderr), patch.object(retry.time, 'sleep') as sleep:
                error = subprocess.CompletedProcess(args, 1, '', stderr)
                with patch.object(retry.subprocess, 'run', return_value=error) as run:
                    self.assertIs(retry.run_gh(*args), error)
                    self.assertEqual(run.call_count, attempts)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4][:attempts - 1])

        with patch.object(retry.time, 'sleep'), patch.object(retry.subprocess, 'run', side_effect=[
                subprocess.TimeoutExpired('gh', 15),
                subprocess.CompletedProcess(('gh', 'run', 'list'), 0, '[]', ''),
        ]) as run:
            self.assertEqual(retry.run_gh('run', 'list').stdout, '[]')
            self.assertEqual(run.call_count, 2)


class UnacquiredJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='issue-226-')
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.gh = self.dir / 'gh'
        self.gh.write_text(FAKE_GH)
        self.gh.chmod(0o755)
        self.state = self.dir / 'state.json'
        self.log = self.dir / 'log'
        self.log.touch()

    def serve(self, jobs, annotations=None, **extra):
        self.state.write_text(json.dumps({'jobs': jobs, 'annotations': annotations or {}, **extra}))

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('GITHUB_', 'GH_', 'PYTHON'))}
        env.update(GH_BIN=str(self.gh), FAKE_GH_STATE=str(self.state), FAKE_GH_LOG=str(self.log))
        env.update(extra)
        return env

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def reruns(self):
        return [c for c in self.calls() if c[:2] == ['run', 'rerun']]

    def unacquired_jobs(self, command, attempt=1, *extra):
        return subprocess.run([sys.executable, str(SCRIPT), command, '--repository', REPO,
                               '--run-id', str(RUN_ID), '--attempt', str(attempt), '--head-sha', 'a' * 40, *extra],
                              capture_output=True, text=True, env=self.env(), timeout=30)

    # --- rerun ---------------------------------------------------------------

    def test_reruns_a_run_whose_job_never_got_a_runner(self):
        self.serve([SUCCESS, UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]})
        p = self.unacquired_jobs('rerun', 1)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('::warning title=Hosted runner not acquired::Build macos-arm64 (attempt 1)', p.stdout)
        self.assertEqual(self.reruns(), [['run', 'rerun', str(RUN_ID), '--failed', '--repo', REPO]])
        self.assertTrue(any('attempts/1/jobs' in ' '.join(c) for c in self.calls()))

    def test_mixed_failures_block_the_write_unless_the_gate_explains_it(self):
        gate = job(9, 'Pipeline Status', 'failure', steps=3, runner='ubuntu')
        gate['steps'] = [{'name': 'Checkout', 'conclusion': 'success'},
                         {'name': 'Check aggregate pipeline status', 'conclusion': 'failure'}]
        mixed = {**gate, 'steps': [*gate['steps'], {'name': 'Cleanup', 'conclusion': 'failure'}]}
        diagnostic = {'title': 'Hosted runner not acquired',
                      'message': 'Build macos-arm64. GitHub could not provide a runner'}
        for other, evidence, count in [(REAL_FAILURE, [], 0), (SUPERSEDED_QUEUED, [], 0),
                                       (mixed, [diagnostic], 0), (gate, [], 0), (gate, [diagnostic], 1)]:
            self.log.write_text('')
            self.serve([UNACQUIRED, other], {'1': [{'message': NOT_ACQUIRED}], '9': evidence})
            result = self.unacquired_jobs('rerun')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(self.reruns()), count, result.stdout)

    def test_transport_retry_rechecks_the_attempt(self):
        self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]}, ambiguous=True)
        result = self.unacquired_jobs('rerun')
        self.assertIn('Run changed', result.stderr)
        self.assertEqual(len(self.reruns()), 1)

    def test_stale_attempt_conflicting_id_and_incomplete_jobs_block_writes(self):
        for current in [{'run_attempt': 2}, {'status': 'in_progress'}, {'conclusion': 'success'},
                        {'head_sha': 'b' * 40}]:
            self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]}, current=current)
            self.assertEqual(self.unacquired_jobs('rerun').returncode, 0)
        self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED},
                                         {'message': 'Other failure', 'annotation_level': 'failure'}]})
        self.assertEqual(self.unacquired_jobs('rerun').returncode, 0)
        for runner, message in [(42, NOT_ACQUIRED), (0, NOT_ACQUIRED + ' extra')]:
            self.serve([{**UNACQUIRED, 'runner_id': runner}], {'1': [{'message': message}]})
            self.assertEqual(self.unacquired_jobs('rerun').returncode, 0)
        for page in [{'jobs': [UNACQUIRED]}, {'jobs': [UNACQUIRED], 'total_count': 2},
                     {'jobs': [UNACQUIRED] * 2, 'total_count': 2}]:
            self.serve([], {'1': [{'message': NOT_ACQUIRED}]}, job_pages=[page])
            self.assertNotEqual(self.unacquired_jobs('rerun').returncode, 0)
        self.assertEqual(self.reruns(), [])

    def test_assigned_timeout_diagnosed_separately_and_never_replayed(self):
        assigned = dict(job(7, 'Test (macos-26, Rust 1.101.0)', 'cancelled', runner='GitHub Actions 42'),
                        runner_id=42, runner_group_name='GitHub Actions')
        timeout = {'annotation_level': 'failure',
                   'message': 'The job has exceeded the maximum execution time of 30m0s'}
        for fields, evidence, diagnosed in [({}, [timeout], True), ({}, [], False),
                                            ({'steps': [{'name': 'Run tests'}]}, [timeout], False),
                                            ({'runner_group_name': 'private'}, [timeout], False)]:
            self.serve([UNACQUIRED, {**assigned, **fields}], {'1': [{'message': NOT_ACQUIRED}], '7': evidence})
            for command in ['list', 'rerun']:
                result = self.unacquired_jobs(command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual('Assigned hosted runner timeout' in result.stderr, diagnosed)
        self.assertEqual(self.reruns(), [])

    def test_missing_pages_are_not_empty_results(self):
        for key, invalid, empty in [('job_pages', [[], [{}], [{'jobs': [1]}]], [{'jobs': [], 'total_count': 0}]),
                                    ('annotation_pages', [[], [{}], [[1]]], [[]])]:
            for pages in [*invalid, empty]:
                self.serve([UNACQUIRED], {}, **{key: pages})
                report = self.unacquired_jobs('list')
                self.assertEqual(report.returncode, 0)
                self.assertEqual('Could not inspect' in report.stderr, pages != empty)
                result = self.unacquired_jobs('rerun')
                self.assertEqual(result.returncode, int(pages != empty), result.stderr)
                self.assertNotIn('every job reached', result.stdout)
                self.assertEqual(self.reruns(), [])

    def test_second_attempt_is_still_rerun(self):
        self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]}, current={'run_attempt': 2})
        p = self.unacquired_jobs('rerun', 2)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.reruns()), 1)

    def test_reruns_when_the_acquisition_annotation_is_beyond_the_first_page(self):
        for preceding in (30, 100, 200):
            with self.subTest(preceding=preceding):
                self.log.write_text('')
                annotations = [{'message': 'Unrelated diagnostic'}] * preceding
                self.serve([UNACQUIRED], {'1': [*annotations, {'message': NOT_ACQUIRED}]})
                p = self.unacquired_jobs('rerun', 1)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(len(self.reruns()), 1, p.stdout)

    def test_third_attempt_gives_up_loudly_with_the_manual_command(self):
        self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]}, current={'run_attempt': 3})
        p = self.unacquired_jobs('rerun', 3)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn('::error title=Hosted runner not acquired::Build macos-arm64 found no hosted '
                      'runner in 3 attempts', p.stdout)
        self.assertIn(f'gh run rerun {RUN_ID} --failed --repo {REPO}', p.stdout)
        self.assertEqual(self.reruns(), [])

    def test_jobs_with_steps_a_runner_or_success_are_never_rerun(self):
        started_or_successful = [
            REAL_FAILURE,
            job(6, 'Steps only', 'failure', steps=1),
            job(7, 'Runner only', 'failure', runner='GitHub Actions 2'),
            job(8, 'Successful without steps', 'success'),
        ]
        self.serve(started_or_successful, {
            str(entry['id']): [{'message': NOT_ACQUIRED}] for entry in started_or_successful
        })
        p = self.unacquired_jobs('rerun', 1)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn('leaving the run as it is', p.stdout)
        self.assertEqual(self.reruns(), [])
        # None meet all the structural requirements for an annotation lookup.
        self.assertFalse(any('check-runs' in ' '.join(c) for c in self.calls()))

    def test_a_queued_job_cancelled_without_the_annotation_is_not_rerun(self):
        # A supersede also cancels queued jobs that never got a runner.
        annotations = [{'message': 'The operation was canceled.'}] * 101
        self.serve([REAL_FAILURE, SUPERSEDED_QUEUED], {'3': annotations})
        p = self.unacquired_jobs('rerun', 1)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.reruns(), [])

    def test_failure_conclusion_with_the_annotation_also_counts(self):
        self.serve([job(5, 'Build macos-x64', 'failure')], {'5': [{'message': NOT_ACQUIRED}]})
        p = self.unacquired_jobs('rerun', 1)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(len(self.reruns()), 1)

    def test_a_superseded_run_is_not_rerun(self):
        self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]}, newest_run=RUN_ID + 1)
        p = self.unacquired_jobs('rerun', 1)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn('a newer run of this workflow exists', p.stdout)
        self.assertEqual(self.reruns(), [])

    def test_dry_run_does_not_rerun(self):
        self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]})
        p = self.unacquired_jobs('rerun', 1, '--dry-run')
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn('Dry run', p.stdout)
        self.assertEqual(self.reruns(), [])

    def test_api_errors_fail_the_rerun_job(self):
        self.serve([UNACQUIRED], api_fails=True)
        p = self.unacquired_jobs('rerun', 1)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('Resource not accessible', p.stderr)

    # --- list and the status gate ------------------------------------------

    def test_list_prints_only_unacquired_jobs(self):
        self.serve([SUCCESS, REAL_FAILURE, UNACQUIRED, SUPERSEDED_QUEUED],
                   {'1': [{'message': NOT_ACQUIRED}], '3': []})
        p = self.unacquired_jobs('list', 1)
        self.assertEqual((p.returncode, p.stdout), (0, 'Build macos-arm64\n'), p.stderr)

    def test_list_is_best_effort_when_the_api_is_unavailable(self):
        self.serve([], api_fails=True)
        p = self.unacquired_jobs('list', 1)
        self.assertEqual((p.returncode, p.stdout), (0, ''))
        self.assertIn('Could not inspect jobs', p.stderr)

    def gate(self, needs, **extra):
        env = self.env(NEEDS_JSON=json.dumps(needs), RUN_SHA='a' * 40, BRANCH_HEAD_SHA='a' * 40,
                       WORKFLOW_FILE=str(ROOT / '.github/workflows/desktop-release.yml'),
                       GITHUB_REF='refs/heads/main', **extra)
        return subprocess.run(['bash', str(GATE)], capture_output=True, text=True, env=env,
                              cwd=ROOT, timeout=60)

    def test_gate_names_the_unacquired_job_and_stays_red(self):
        self.serve([SUCCESS, UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]})
        p = self.gate({'resolve': {'result': 'success'}, 'build': {'result': 'cancelled'}},
                      GH_TOKEN='t', GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID=str(RUN_ID),
                      GITHUB_RUN_ATTEMPT='2')
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn('::error title=Hosted runner not acquired::Build macos-arm64. GitHub could not '
                      'provide a runner, so no code ran', p.stdout)
        self.assertIn('rerun-infrastructure-failures.yml', p.stdout)
        self.assertTrue(any('attempts/2/jobs' in ' '.join(c) for c in self.calls()))

    def test_gate_reports_unacquired_jobs_behind_a_failure_result_too(self):
        annotations = [{'message': 'Unrelated diagnostic'}] * 100
        self.serve([job(5, 'Build macos-x64', 'failure')],
                   {'5': [*annotations, {'message': NOT_ACQUIRED}]})
        p = self.gate({'build': {'result': 'failure'}}, GH_TOKEN='t', GITHUB_REPOSITORY=REPO,
                      GITHUB_RUN_ID=str(RUN_ID))
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn('Hosted runner not acquired::Build macos-x64', p.stdout)

    def test_gate_without_a_token_behaves_as_before(self):
        self.serve([UNACQUIRED], {'1': [{'message': NOT_ACQUIRED}]})
        p = self.gate({'build': {'result': 'failure'}})
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertNotIn('Hosted runner not acquired', p.stdout)
        self.assertEqual(self.calls(), [])

    def test_gate_does_not_query_the_api_for_a_green_run(self):
        self.serve([SUCCESS])
        p = self.gate({'build': {'result': 'success'}}, GH_TOKEN='t', GITHUB_REPOSITORY=REPO,
                      GITHUB_RUN_ID=str(RUN_ID))
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.calls(), [])

    def test_gate_survives_an_unreadable_api(self):
        self.serve([], api_fails=True)
        p = self.gate({'build': {'result': 'failure'}}, GH_TOKEN='t', GITHUB_REPOSITORY=REPO,
                      GITHUB_RUN_ID=str(RUN_ID))
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn('Pipeline failed::Failing jobs: build', p.stdout)

    # --- wiring ------------------------------------------------------------

    def test_rerun_workflow_watches_every_gated_workflow_but_itself(self):
        text = WORKFLOW.read_text()
        gated = []
        for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
            body = path.read_text()
            if 'bash scripts/check-pipeline-status.sh' in body and path != WORKFLOW:
                gated.append(body.splitlines()[0].removeprefix('name: ').strip())
                self.assertIn('GH_TOKEN: ${{ github.token }}', body, path.name)
                self.assertIn('      actions: read\n      checks: read\n', body, path.name)
        self.assertGreaterEqual(len(gated), 6)
        for name in gated:
            self.assertIn(f'      - {name}\n', text)
        self.assertNotIn('      - Rerun infrastructure failures\n', text)
        self.assertIn("if: github.event.workflow_run.conclusion == 'failure'", text)
        self.assertIn('actions: write', text)
        self.assertIn('persist-credentials: false', text)
        self.assertIn('python3 scripts/unacquired-jobs.py rerun', text)


if __name__ == '__main__':
    unittest.main()
