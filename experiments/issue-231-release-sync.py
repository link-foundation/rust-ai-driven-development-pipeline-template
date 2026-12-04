#!/usr/bin/env python3
"""Actual release CLI against local Git origins and a local registry; no publication."""
import http.server
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ReleaseSync(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Registry(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send_response(404)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')

        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Registry)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.temp = tempfile.TemporaryDirectory(prefix='issue-231-tools-')
        cls.scripts = Path(cls.temp.name) / 'scripts'
        shutil.copytree(ROOT / 'scripts', cls.scripts)
        for path in cls.scripts.rglob('*.rs'):
            path.write_text(path.read_text().replace('https://crates.io',
                            f'http://127.0.0.1:{cls.server.server_port}'))
        cls.runner = shutil.which('rust-script')
        subprocess.run([cls.runner, '--wrapper', 'true', str(cls.scripts / 'version-and-commit.rs')],
                       env={**os.environ, 'RUST_LOG': 'error'}, check=True)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.temp.cleanup()

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix='issue-231-repo-')
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.origin, self.work, self.other = [self.root / p for p in ('origin.git', 'release', 'other')]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        self.env.pop('RUST_ROOT', None)
        self.env.pop('RELEASE_TESTED_SHA', None)
        self.env['RUST_LOG'] = 'error'
        self.command(self.root, 'git', 'init', '--bare', '-q', '-b', 'main', str(self.origin))
        self.command(self.root, 'git', 'clone', '-q', str(self.origin), str(self.work))
        self.write(self.work, 'Cargo.toml', '[package]\nname="fixture"\nversion="1.0.0"\n')
        self.write(self.work, 'Cargo.lock', 'version = 3\n[[package]]\nname="fixture"\nversion="1.0.0"\n')
        self.write(self.work, 'src/lib.rs', 'pub fn fixture() {}\n')
        self.write(self.work, 'CHANGELOG.md', '## [1.0.0]\n\nOriginal.\n')
        self.write(self.work, 'changelog.d/fix.md', '---\nbump: patch\n---\n\n### Fixed\n- A fix.\n')
        self.write(self.work, 'package.json', '{"name":"native-fixture","version":"1.0.0","scripts":{"test":"node test.js"}}\n')
        self.write(self.work, 'package-lock.json', '{"name":"native-fixture","version":"1.0.0","lockfileVersion":3,"packages":{"":{"name":"native-fixture","version":"1.0.0"}}}\n')
        self.commit(self.work)
        self.command(self.work, 'git', 'push', '-qu', 'origin', 'main')
        self.command(self.root, 'git', 'clone', '-q', str(self.origin), str(self.other))
        self.validated = self.git(self.work, 'rev-parse', 'HEAD')

    def command(self, cwd, *args, check=True):
        return subprocess.run(args, cwd=cwd, env=self.env, check=check,
                              capture_output=True, text=True, timeout=45)

    def git(self, cwd, *args):
        return self.command(cwd, 'git', *args).stdout.strip()

    def write(self, cwd, path, content):
        path = cwd / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def commit(self, cwd):
        self.git(cwd, 'add', '.')
        self.git(cwd, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-qm', 'fixture')

    def advance(self, path, content):
        self.write(self.other, path, content)
        self.commit(self.other)
        self.git(self.other, 'push', '-q', 'origin', 'main')
        return self.git(self.other, 'rev-parse', 'HEAD')

    def race(self, path, content, second=None):
        self.write(self.other, path, content)
        self.commit(self.other)
        commits = [self.git(self.other, 'rev-parse', 'HEAD')]
        if second:
            self.write(self.other, *second)
            self.commit(self.other)
            commits.append(self.git(self.other, 'rev-parse', 'HEAD'))
        # Advance before Git advertises remote refs, so the real push reports
        # a non-fast-forward rather than a server-side ref-lock failure.
        tools = self.root / 'bin'
        tools.mkdir()
        marker = self.root / 'race-pending'
        marker.write_text('0')
        real_git = shutil.which('git')
        shim = tools / 'git'
        shim.write_text("#!/usr/bin/env python3\nimport os, pathlib, subprocess, sys\n"
                        + "marker = pathlib.Path(" + repr(str(marker)) + ")\n"
                        + "commits = " + repr(commits) + "\nindex = int(marker.read_text())\n"
                        + "if sys.argv[1] == 'push' and (len(sys.argv) == 2 or '--atomic' in sys.argv) and index < len(commits):\n"
                        + "    marker.write_text(str(index + 1))\n"
                        + "    subprocess.run([" + repr(real_git) + ", '-C', " + repr(str(self.other))
                        + ", 'push', '-q', 'origin', commits[index] + ':main'], check=True)\n"
                        + "os.execv(" + repr(real_git) + ", [" + repr(real_git) + ", *sys.argv[1:]])\n")
        shim.chmod(0o755)
        self.env['PATH'] = str(tools) + os.pathsep + self.env['PATH']

    def release(self):
        self.remote_manifest = self.git(self.root, '--git-dir', str(self.origin), 'show', 'main:' + getattr(self, 'manifest_path', 'Cargo.toml'))
        return self.command(self.work, self.runner, str(self.scripts / 'version-and-commit.rs'),
                            '--bump-type', 'patch', check=False)

    def assert_refused(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('validated source', result.stderr)
        self.assertEqual(self.git(self.root, '--git-dir', str(self.origin), 'tag'), '')
        self.assertEqual(self.remote_manifest, self.git(self.root, '--git-dir', str(self.origin), 'show', 'main:' + getattr(self, 'manifest_path', 'Cargo.toml')))

    def monorepo(self, external=False):
        (self.work / 'rust').mkdir()
        for path in ['Cargo.toml', 'Cargo.lock', 'src', 'CHANGELOG.md', 'changelog.d']:
            self.git(self.work, 'mv', path, 'rust/')
        self.manifest_path = 'rust/Cargo.toml'
        if external:
            with (self.work / self.manifest_path).open('a') as f:
                f.write('[dependencies]\nshared={path="../shared"}\n')
            self.write(self.work, 'shared/Cargo.toml', '[package]\nname="shared"\nversion="1.0.0"\n')
        self.write(self.work, '.changeset/fix.md', '---\n"js": patch\n---\nRelease.\n')
        self.write(self.work, 'python/pyproject.toml', '[project]\nname="sibling"\nversion="1.0.0"\n')
        self.write(self.work, 'csharp/Sibling.csproj', '<Project><PropertyGroup><Version>1.0.0</Version></PropertyGroup></Project>\n')
        self.commit(self.work)
        self.git(self.work, 'push', '-q', 'origin', 'main')
        self.git(self.other, 'pull', '-q', '--ff-only')
        self.validated = self.git(self.work, 'rev-parse', 'HEAD')

    def test_tag_rule_rejection_leaves_both_remote_refs_unchanged(self):
        hook = self.origin / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\nwhile read -r old new ref; do\n'
                        '  case "$ref" in refs/tags/*) exit 1 ;; esac\n'
                        'done\n')
        hook.chmod(0o755)
        self.env['RELEASE_TESTED_SHA'] = self.validated
        result = self.release()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.origin, 'rev-parse', 'main'), self.validated)
        self.assertEqual(self.git(self.origin, 'tag'), '')
        self.assertEqual(self.git(self.work, 'tag'), '')
        self.assertIn('Push declined by repository rules', result.stderr)

    def test_release_pushes_only_the_annotated_tag_for_its_branch_commit(self):
        self.git(self.work, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                 'tag', '-a', 'unrelated', '-m', 'Do not publish')
        self.git(self.work, 'config', 'push.followTags', 'true')
        self.env['RELEASE_TESTED_SHA'] = self.validated
        result = self.release()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.origin, 'tag'), 'v1.0.1')
        self.assertEqual(self.git(self.origin, 'cat-file', '-t', 'v1.0.1'), 'tag')
        self.assertEqual(self.git(self.origin, 'rev-parse', 'v1.0.1^{}'),
                         self.git(self.origin, 'rev-parse', 'main'))
        self.assertEqual(self.git(self.origin, 'rev-parse', 'main^'), self.validated)

    def test_workflow_receipt_refuses_a_different_tree_even_for_metadata_only(self):
        for advance in (self.advance, self.race):
            with self.subTest(advance=advance.__name__):
                self.setUp()
                self.env['RELEASE_TESTED_SHA'] = self.validated
                advance('package.json',
                        '{"name":"native-fixture","version":"1.0.1","scripts":{"test":"node test.js"}}\n')
                result = self.release()
                self.assert_refused(result)
                self.assertIn("own CI release it", result.stderr)
                self.assertEqual(self.git(self.work, 'tag'), '')

    def test_workflow_receipt_can_retry_on_the_same_git_tree(self):
        self.env['RELEASE_TESTED_SHA'] = self.validated
        self.race('src/lib.rs', 'pub fn fixture() {}\n')
        result = self.release()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.origin, 'rev-parse', 'main^'),
                         self.git(self.other, 'rev-parse', 'HEAD'))
        self.assertEqual(self.git(self.origin, 'rev-parse', 'v1.0.1^{}'),
                         self.git(self.origin, 'rev-parse', 'main'))

    def test_workflow_receipt_must_match_the_initial_head(self):
        self.env['RELEASE_TESTED_SHA'] = '0' * 40
        result = self.release()
        self.assert_refused(result)
        self.assertEqual(self.git(self.work, 'rev-parse', 'HEAD'), self.validated)

    def test_sibling_releases_preserve_rust_release_initially_and_after_push_race(self):
        for race in [False, True]:
            with self.subTest(race=race):
                self.setUp()
                self.monorepo()
                self.git(self.other, 'rm', '.changeset/fix.md')
                self.write(self.other, 'python/pyproject.toml', '[project]\nname="sibling"\nversion="1.0.1"\n')
                self.write(self.other, 'csharp/Sibling.csproj', '<Project><PropertyGroup><Version>1.0.1</Version></PropertyGroup></Project>\n')
                if race:
                    self.race('js/package.json', '{"version":"1.0.1"}\n')
                else:
                    self.advance('js/package.json', '{"version":"1.0.1"}\n')
                result = self.release()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                remote = self.git(self.work, 'rev-parse', 'HEAD')
                self.assertEqual(self.git(self.work, 'rev-parse', 'rust_v1.0.1^{}'), remote)
                self.assertIn('1.0.1', self.git(self.work, 'show', 'HEAD:python/pyproject.toml'))
                self.assertFalse((self.work / '.changeset/fix.md').exists())
                self.assertEqual((self.work / 'rust/src/lib.rs').read_text(), 'pub fn fixture() {}\n')

    def test_monorepo_rust_shared_and_external_dependency_changes_still_fail_closed(self):
        for path, content in {
            'rust/src/lib.rs': 'pub fn untested() {}\n',
            '.github/workflows/new.yml': 'name: untested\n',
            'scripts/new.sh': 'echo untested\n',
            'Cargo.toml': '[workspace]\nmembers=["rust"]\n',
            '.changeset/fix.md': 'Untested fragment edit.\n',
            'rust/Cargo.toml': '[package]\nname="fixture"\nversion="1.0.0"\n[dependencies]\nother="1"\n',
        }.items():
            with self.subTest(path=path):
                self.setUp()
                self.monorepo()
                self.advance(path, content)
                self.assert_refused(self.release())
        self.setUp()
        self.monorepo(external=True)
        self.advance('shared/src/lib.rs', 'pub fn untested_dependency() {}\n')
        self.assert_refused(self.release())

    def test_initial_source_change_is_rejected(self):
        remote = self.advance('src/lib.rs', 'pub fn untested() {}\n')
        self.assert_refused(self.release())
        self.assertEqual(self.git(self.work, 'rev-parse', 'HEAD'), self.validated)
        self.assertEqual(self.git(self.root, '--git-dir', str(self.origin), 'rev-parse', 'main'), remote)

    def test_initial_dependency_change_is_rejected(self):
        self.advance('Cargo.toml', '[package]\nname="fixture"\nversion="1.0.1"\n[dependencies]\nevil="1"\n')
        self.assert_refused(self.release())

    def test_concurrent_source_push_is_rejected(self):
        self.race('src/new.rs', 'pub fn untested() {}\n')
        self.assert_refused(self.release())
        self.assertFalse((self.work / 'src/new.rs').exists())

    def test_concurrent_dependency_push_is_rejected(self):
        self.race('package.json', '{"name":"native-fixture","version":"1.0.1","dependencies":{"evil":"1"}}\n')
        self.assert_refused(self.release())

    def test_second_push_race_rechecks_the_original_validated_source(self):
        self.race('package.json', '{"name":"native-fixture","version":"1.0.1","scripts":{"test":"node test.js"}}\n',
                  second=('src/lib.rs', 'pub fn untested_second_race() {}\n'))
        result = self.release()
        self.assert_refused(result)
        self.assertIn('attempt 1/3', result.stderr)
        self.assertEqual((self.root / 'race-pending').read_text(), '2')
        self.assertEqual((self.work / 'src/lib.rs').read_text(), 'pub fn fixture() {}\n')

    def metadata(self, race):
        content = '{"name":"native-fixture","version":"1.0.1","scripts":{"test":"node test.js"}}\n'
        if race:
            self.race('package.json', content)
        else:
            self.advance('package.json', content)
        result = self.release()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        remote = self.git(self.root, '--git-dir', str(self.origin), 'rev-parse', 'main')
        self.assertEqual(self.git(self.root, '--git-dir', str(self.origin), 'rev-parse', 'v1.0.1^{}'), remote)
        self.assertIn('1.0.1', (self.work / 'package.json').read_text())
        self.assertEqual((self.work / 'src/lib.rs').read_text(), 'pub fn fixture() {}\n')

    def test_initial_metadata_only_release_is_allowed(self):
        self.metadata(False)

    def test_concurrent_metadata_only_release_is_allowed(self):
        self.metadata(True)

    def test_initial_cargo_version_and_local_lock_metadata_are_allowed(self):
        self.write(self.other, 'Cargo.lock', 'version = 3\n[[package]]\nname="fixture"\nversion="1.0.1"\n')
        self.advance('Cargo.toml', '[package]\nname="fixture"\nversion="1.0.1"\n')
        result = self.release()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.work, 'rev-parse', 'v1.0.2^{}'), self.git(self.work, 'rev-parse', 'HEAD'))

    def test_initial_npm_lock_version_metadata_is_allowed(self):
        self.advance('package-lock.json', '{"name":"native-fixture","version":"1.0.1","lockfileVersion":3,"packages":{"":{"name":"native-fixture","version":"1.0.1"}}}\n')
        result = self.release()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dependency_and_unsupported_metadata_changes_are_rejected(self):
        cases = {
            'Cargo.lock': 'version = 3\n[[package]]\nname="fixture"\nversion="1.0.0"\n[[package]]\nname="external"\nversion="2.0.0"\nsource="registry+https://example.invalid"\n',
            'package-lock.json': '{"name":"native-fixture","version":"1.0.1","lockfileVersion":3,"packages":{"":{"name":"native-fixture","version":"1.0.1","dependencies":{"external":"2"}}}}\n',
            'package.json': '{"name":"native-fixture","version":"1.0.1","scripts":{"test":"evil"}}\n',
            'nested/Cargo.toml': '[package]\nname="new"\nversion="1.0.0"\n',
            'changelog.d/fix.md': '### Fixed\n- Untested behavior.\n',
            'changelog.d/new.md': '### Fixed\n- Untested behavior.\n',
            '.github/workflows/new.yml': 'name: untested\n',
            'tests/fixtures/package.json': '{"version":"2.0.0"}\n',
        }
        for path, content in cases.items():
            with self.subTest(path=path):
                self.setUp()
                self.advance(path, content)
                self.assert_refused(self.release())
                self.assertEqual(self.git(self.work, 'rev-parse', 'HEAD'), self.validated)

    def test_consumed_fragments_and_changelog_are_allowed(self):
        (self.other / 'changelog.d/fix.md').unlink()
        self.advance('CHANGELOG.md', '## [1.0.1]\n\nConcurrent release.\n')
        result = self.release()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipIf(os.name == 'nt', 'POSIX symlink fixture')
    def test_symlink_metadata_is_rejected(self):
        (self.other / 'package.json').unlink()
        (self.other / 'package.json').symlink_to('src/lib.rs')
        self.commit(self.other)
        self.git(self.other, 'push', '-q', 'origin', 'main')
        self.assert_refused(self.release())

    def test_missing_version_is_not_equivalent_metadata(self):
        self.advance('package.json', '{"name":"native-fixture","scripts":{"test":"node test.js"}}\n')
        self.assert_refused(self.release())

    def test_fetch_failure_is_fatal(self):
        self.git(self.work, 'remote', 'set-url', 'origin', str(self.root / 'missing.git'))
        self.assert_refused(self.release())
        self.assertEqual(self.git(self.work, 'rev-parse', 'HEAD'), self.validated)


if __name__ == '__main__':
    unittest.main()
