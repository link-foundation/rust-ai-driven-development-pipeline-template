#!/usr/bin/env python3
"""Offline CLI regressions: missing Git evidence must not become no-change outputs."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/detect-code-changes.rs'


class GitEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = shutil.which('rust-script')
        cls.git = shutil.which('git')
        if not cls.runner or not cls.git:
            raise RuntimeError('rust-script and git are required')
        # Complete compilation before the per-probe deadlines start.
        subprocess.run([cls.runner, '--wrapper', 'true', str(SCRIPT)], cwd=ROOT,
                       env={**os.environ, 'RUST_LOG': 'error'}, check=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='issue-228-git-')
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        self.output = self.work / 'outputs'
        self.env.update(RUST_LOG='error', GITHUB_EVENT_NAME='push', GITHUB_OUTPUT=str(self.output))
        self.command([self.git, 'init', '-q', '-b', 'main'], check=True)
        for key, value in [('user.name', 'Test'), ('user.email', 'test@example.invalid')]:
            self.command([self.git, 'config', key, value], check=True)
        (self.work / 'src').mkdir()
        (self.work / 'src/lib.rs').write_text('pub fn fixture() {}\n')
        (self.work / 'Cargo.toml').write_text('[package]\nname="fixture"\nversion="1.0.0"\n')
        self.command([self.git, 'add', '.'], check=True)
        self.command([self.git, 'commit', '-qm', 'initial'], check=True)

    def command(self, args, **options):
        return subprocess.run(args, cwd=self.work, env=self.env, capture_output=True,
                              text=True, timeout=30, **options)

    def run_detector(self):
        return self.command([self.runner, str(SCRIPT)])

    def assert_no_claim(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('-changed=', result.stdout)
        self.assertFalse(self.output.exists(), result.stdout + result.stderr)

    def test_missing_checkout(self):
        shutil.rmtree(self.work / '.git')
        self.assert_no_claim(self.run_detector())

    def test_corrupt_head(self):
        (self.work / '.git/HEAD').write_text('invalid HEAD\n')
        self.assert_no_claim(self.run_detector())

    def mock_git(self, failed_command):
        tools = self.work / 'tools'
        tools.mkdir(exist_ok=True)
        shim = tools / 'git'
        shim.write_text('''#!/usr/bin/env python3
import os, sys
if os.environ['FAIL_GIT'] in ('all', sys.argv[1]):
    sys.stderr.write('injected Git evidence failure\\n')
    sys.exit(42)
os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *sys.argv[1:]])
''')
        shim.chmod(0o755)
        self.env.update(FAIL_GIT=failed_command, REAL_GIT=self.git,
                        PATH=str(tools) + os.pathsep + os.environ['PATH'])

    def test_initial_commit_and_successful_empty_diff_are_distinct(self):
        result = self.run_detector()
        self.assertEqual(result.returncode, 0, result.stderr)
        initial = dict(line.split('=', 1) for line in self.output.read_text().splitlines())
        self.assertEqual(initial['rs-changed'], 'true')
        self.assertEqual(initial['compare-base'], '')
        initial_sha = self.command([self.git, 'rev-parse', 'HEAD'], check=True).stdout.strip()
        self.output.unlink()
        self.command([self.git, 'commit', '--allow-empty', '-qm', 'empty'], check=True)
        result = self.run_detector()
        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = dict(line.split('=', 1) for line in self.output.read_text().splitlines())
        self.assertEqual(outputs.pop('compare-base'), initial_sha)
        self.assertEqual(len(outputs), 5)
        self.assertTrue(all(value == 'false' for value in outputs.values()))
        self.assertNotIn('checking the full tree', result.stdout)

    def test_failed_git_evidence_is_fatal(self):
        for operation in ['all', 'rev-parse', 'cat-file', 'ls-tree']:
            with self.subTest(operation=operation):
                self.mock_git(operation)
                result = self.run_detector()
                self.assert_no_claim(result)
                self.assertIn('injected Git evidence failure', result.stderr)
        self.command([self.git, 'commit', '--allow-empty', '-qm', 'empty'], check=True)
        self.mock_git('diff')
        result = self.run_detector()
        self.assert_no_claim(result)
        self.assertIn('injected Git evidence failure', result.stderr)

    def test_pr_diff_failure_does_not_fall_back_to_base_diff(self):
        self.command([self.git, 'checkout', '-qb', 'feature'], check=True)
        (self.work / 'src/lib.rs').write_text('pub fn changed() {}\n')
        self.command([self.git, 'commit', '-qam', 'feature change'], check=True)
        self.command([self.git, 'checkout', '-q', 'main'], check=True)
        self.command([self.git, 'merge', '--no-ff', '-qm', 'synthetic merge', 'feature'], check=True)
        self.env['GITHUB_EVENT_NAME'] = 'pull_request'
        self.mock_git('diff')
        result = self.run_detector()
        self.assert_no_claim(result)
        self.assertIn('injected Git evidence failure', result.stderr)

    def test_output_write_failure_remains_fatal(self):
        self.env['GITHUB_OUTPUT'] = str(self.work)
        result = self.run_detector()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('GITHUB_OUTPUT', result.stderr)

    def test_multi_commit_push_and_docs_followup_require_real_code_receipts(self):
        baseline = self.command([self.git, 'rev-parse', 'HEAD'], check=True).stdout.strip()
        (self.work / 'src/lib.rs').write_text('pub fn fixture_changed() {}\n')
        self.command([self.git, 'commit', '-qam', 'change Rust'], check=True)
        code = self.command([self.git, 'rev-parse', 'HEAD'], check=True).stdout.strip()
        (self.work / 'notes.md').write_text('# Documentation\n')
        self.command([self.git, 'add', '.'], check=True)
        self.command([self.git, 'commit', '-qm', 'change only docs'], check=True)
        head = self.command([self.git, 'rev-parse', 'HEAD'], check=True).stdout.strip()
        shim = self.work / 'gh'
        shim.write_text('''#!/usr/bin/env python3
import json, os, sys
from urllib.parse import parse_qs, urlsplit

query = urlsplit(sys.argv[2])
tested = parse_qs(query.query).get("head_sha", [])
older = json.loads(os.environ["OLDER_RUN"])
pending = json.loads(os.environ["PENDING_RUN"])
assert "status" not in parse_qs(query.query)
if "/workflows/" in query.path:
    runs = [older] if tested == [older["head_sha"]] else [older, pending]
    print(json.dumps({"total_count": len(runs), "workflow_runs": runs}))
elif query.path.endswith("/attempts/2/jobs"):
    jobs = [{"name": name, "run_id": older["id"], "run_attempt": 2,
             "status": "completed", "conclusion": "success"}
            for name in json.loads(os.environ["CODE_JOBS"])]
    print(json.dumps({"total_count": len(jobs), "jobs": jobs}))
elif query.path.endswith("/runs/1"):
    print(json.dumps(older))
else:
    sys.exit(1)
''')
        shim.chmod(0o755)
        run = dict(id=1, run_number=1, run_attempt=2, head_sha=baseline, head_branch='main',
                   event='push', status='completed', conclusion='success')
        jobs = ['javascript-first / javascript-first', 'Detect Changes', 'Cargo.lock Guard',
                'Lint and Format Check', 'Release Script Tests', 'Test (ubuntu-24.04, Rust 1.100.0)',
                'Test (ubuntu-24.04, Rust 1.85.0)', 'Test (macos-26, Rust 1.100.0)',
                'Test (windows-2025, Rust 1.100.0)', 'Code Coverage', 'Docker Image Build Check',
                'Build Package', 'Pipeline Status']
        payload = self.work / 'event.json'
        self.env.update(GH_BIN=str(shim), GITHUB_REPOSITORY='owner/repo',
                        GITHUB_WORKFLOW_REF='owner/repo/.github/workflows/release.yml@refs/heads/main',
                        GITHUB_EVENT_PATH=str(payload), CODE_JOBS=json.dumps(jobs),
                        OLDER_RUN=json.dumps(run),
                        PENDING_RUN=json.dumps({**run, 'id': 2, 'run_number': 2, 'head_sha': code,
                                                'status': 'queued', 'conclusion': None}))
        for before in (baseline, code):
            with self.subTest(before=before):
                payload.write_text(json.dumps({'ref': 'refs/heads/main', 'before': before, 'after': head}))
                result = self.run_detector()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'compare-base={baseline}', result.stdout)
                self.assertIn('rs-changed=true', result.stdout)

        payload.write_text(json.dumps({'ref': 'refs/heads/main', 'before': baseline, 'after': head}))
        self.env['CODE_JOBS'] = json.dumps(jobs[1:])
        result = self.run_detector()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('No validated comparison base', result.stdout)
        self.assertIn('rs-changed=true', result.stdout)


if __name__ == '__main__':
    unittest.main()
