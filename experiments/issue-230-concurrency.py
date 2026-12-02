#!/usr/bin/env python3
"""Evaluate actual workflow cancellation policies and the terminal gate offline."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WRITERS = {'auto-release', 'manual-release', 'docker-publish', 'docker-merge-manifest',
           'changelog-pr', 'deploy-docs', 'publish', 'finalize'}


def jobs(path):
    content = path.read_text().split('\njobs:\n', 1)[1]
    return [(m.group(1), m.group(2)) for m in re.finditer(
        r'^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)', content, re.M | re.S)]


class Concurrency(unittest.TestCase):
    def event(self, event_name, action):
        evidence = tempfile.NamedTemporaryFile(mode='w')
        self.addCleanup(evidence.close)
        json.dump({'action': action}, evidence)
        evidence.flush()
        return {'GITHUB_EVENT_NAME': event_name, 'GITHUB_EVENT_PATH': evidence.name}

    def test_every_concurrent_job_on_main_and_pr(self):
        for path in (ROOT / '.github/workflows').glob('*.yml'):
            self.assertNotIn('\nconcurrency:', path.read_text().split('\njobs:\n')[0])
            if path.name == 'rerun-infrastructure-failures.yml':
                continue  # Per-run Actions retry coordinator; never a superseded check.
            for name, body in jobs(path):
                if '\n    concurrency:' not in '\n' + body:
                    continue
                group = re.search(r'^      group: (.+)$', body, re.M).group(1)
                for event, action in [('push', None), ('workflow_dispatch', None),
                                      ('pull_request', 'opened'), ('pull_request', 'synchronize')]:
                    expected = str(name not in WRITERS and action == 'synchronize').lower()
                    with self.subTest(workflow=path.name, job=name, event=event, action=action):
                        result = subprocess.run(['bash', 'scripts/read-job-cancel-in-progress.sh'],
                            cwd=ROOT, env={**os.environ, 'WORKFLOW_FILE': str(path),
                            'JOB_NAMES': name, **self.event(event, action)}, text=True,
                            capture_output=True, check=True, timeout=10)
                        self.assertEqual(result.stdout.strip(), name + '\t' + expected)
                if name in WRITERS:
                    self.assertEqual(group, 'main-writer-${{ github.repository }}')
                    self.assertIn('queue: max', body)
                else:
                    self.assertIn("(github.event_name == 'push' && github.sha) || github.run_id", group)
                    self.assertIn("github.event.action == 'synchronize' && github.ref", group)
                if 'matrix:' in body and name not in WRITERS:
                    matrix = body.split('matrix:', 1)[1].split('steps:', 1)[0]
                    dimensions = re.findall(r'^        ([\w-]+):\s*\[', matrix, re.M)
                    if dimensions:
                        for dimension in dimensions:
                            self.assertIn('matrix.' + dimension, group)
                    else:
                        self.assertIn('matrix.', group)

    def test_real_gate_excuses_only_superseded_checks(self):
        for event, action in [('push', None), ('pull_request', 'opened'), ('pull_request', 'synchronize')]:
            ref = 'refs/heads/main' if event == 'push' else 'refs/pull/233/merge'
            for job, superseded, success in [('test', True, True), ('test', False, False),
                                            ('auto-release', True, False), ('auto-release', False, False)]:
                with self.subTest(ref=ref, job=job, superseded=superseded):
                    env = {k: v for k, v in os.environ.items() if not k.startswith(('GH_', 'GITHUB_'))}
                    env.update(NEEDS_JSON='{"' + job + '":{"result":"cancelled"}}',
                               WORKFLOW_FILE=str(ROOT / '.github/workflows/release.yml'),
                               RUN_SHA='1' * 40, BRANCH_HEAD_SHA=('2' if superseded else '1') * 40,
                               GITHUB_REF=ref, HEAD_REF=ref)
                    env.update(self.event(event, action))
                    result = subprocess.run(['bash', 'scripts/check-pipeline-status.sh'], cwd=ROOT,
                                            env=env, text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode == 0, success and action == 'synchronize', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
