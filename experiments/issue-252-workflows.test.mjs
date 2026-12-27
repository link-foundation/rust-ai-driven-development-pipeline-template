import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import YAML from '../.github/dependency-policy/node_modules/yaml/dist/index.js';

function workflow(name) {
  return YAML.parse(readFileSync(new URL(`../.github/workflows/${name}.yml`, import.meta.url), 'utf8'));
}

function jobs(name) {
  return workflow(name).jobs;
}

function fixture(t) {
  const directory = mkdtempSync(join(tmpdir(), 'issue-252-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  return directory;
}

function bash(command, cwd, env = {}) {
  return spawnSync('/bin/bash', ['-e', '-o', 'pipefail', '-c', command], {
    cwd, env: { ...process.env, ...env }, encoding: 'utf8',
  });
}

test('Security filters repository events and runs both CodeQL lanes without TRAP uploads', () => {
  const { on, jobs: security } = workflow('security');
  assert.deepEqual(on.push.paths, on.pull_request.paths);
  for (const required of ['**.rs', '**/Cargo.lock', '**/package-lock.json', '**/requirements*.txt',
    '.github/workflows/**', '.github/codeql/**', 'scripts/check-dependency-graph.sh']) {
    assert.ok(on.push.paths.includes(required));
  }
  assert.ok(on.push.paths.includes('!**/.gitkeep'));
  assert.equal(on.schedule[0].cron, '0 6 * * 1');
  assert.ok(Object.hasOwn(on, 'workflow_dispatch'));
  assert.doesNotMatch(security['detect-changes'].if, /schedule|workflow_dispatch/);
  for (const scan of ['javascript-first', 'dependency-audit', 'codeql', 'dependency-graph']) {
    assert.match(security[scan].if, /github\.event_name == 'schedule' \|\| github\.event_name == 'workflow_dispatch'/);
  }
  assert.match(security.codeql.strategy.matrix.language, /\["rust","actions"\]/);
  const init = security.codeql.steps.find(({ uses }) => uses?.includes('/init@'));
  for (const event of [{ name: 'schedule', attempt: 1 }, { name: 'schedule', attempt: 2 },
    { name: 'push', attempt: 1 }, { name: 'push', attempt: 2 }]) {
    assert.equal(init.with['trap-caching'], false, JSON.stringify(event));
  }
  const analyze = security.codeql.steps.find(({ uses }) => uses?.includes('/analyze@'));
  const extra = JSON.parse(analyze.env.CODEQL_ACTION_EXTRA_OPTIONS);
  assert.deepEqual(extra.database['interpret-results'], ['--logdir=${{ runner.temp }}/codeql-interpreter']);
  const gate = security.codeql.steps.find(({ name }) => name === 'Reject incomplete CodeQL analysis');
  assert.match(gate.run, /codeql-results "\$\{RUNNER_TEMP\}\/codeql-interpreter"/);
  const artifact = security.codeql.steps.find(({ name }) => name === 'Preserve CodeQL reports');
  assert.equal(artifact.with.path, 'codeql-results/');
  const interpreterArtifact = security.codeql.steps.find(({ name }) => name === 'Preserve CodeQL interpreter logs');
  assert.equal(interpreterArtifact.with.path, '${{ runner.temp }}/codeql-interpreter/');
  assert.equal(interpreterArtifact.if, '${{ !cancelled() }}');
  const graph = security['dependency-graph'].steps.find(({ id }) => id === 'graph');
  assert.match(graph.env.REQUIRE, /github\.event_name != 'pull_request' && '--require'/);
  const audits = workflow('dependency-audit');
  for (const audit of ['cargo', 'npm', 'pip']) {
    assert.equal(audits.on.workflow_call.inputs[audit].default, true);
    assert.equal(audits.jobs[`${audit}-audit`].if, `inputs.${audit}`);
  }
});

test('Pages jobs require opt-in and provide actionable setup messages', () => {
  const release = jobs('release');
  const deploy = release['deploy-docs'];
  assert.match(deploy.if, /^vars\.DEPLOY_GITHUB_PAGES == 'true' &&/);
  assert.match(deploy.if, /github\.event_name == 'push' && github\.ref == 'refs\/heads\/main'/);
  assert.match(deploy.if, /github\.event_name == 'workflow_dispatch' && github\.event\.inputs\.release_mode == 'instant'/);

  const notice = release['pipeline-status'].steps.find(({ name }) => name === 'Explain optional Pages deployment');
  assert.equal(notice.if, "vars.DEPLOY_GITHUB_PAGES != 'true'");
  assert.match(bash(notice.run, process.cwd()).stdout, /::notice::.*Source.*GitHub Actions.*DEPLOY_GITHUB_PAGES=true/);
  const configure = deploy.steps.find(({ id }) => id === 'pages');
  assert.equal(configure.uses, 'actions/configure-pages@v6');
  assert.equal(configure['continue-on-error'], undefined);
  const failure = deploy.steps.find(({ name }) => name === 'Explain Pages deployment failure');
  assert.equal(failure.if, "failure() && (steps.pages.outcome == 'failure' || steps.deployment.outcome == 'failure')");
  assert.match(bash(failure.run, process.cwd()).stdout, /::error::.*Source.*GitHub Actions/);
  assert.ok(release['pages-artifact'].steps.some(({ name }) => name === 'Build documentation'));
  assert.ok(deploy.steps.indexOf(configure) < deploy.steps.findIndex(({ id }) => id === 'deployment'));
});

test('the Cargo audit checks every tracked lock with deny warnings and reports missing files', (t) => {
  const runnerTemp = fixture(t);
  const directory = join(runnerTemp, 'audited-source');
  mkdirSync(directory);
  const git = (...args) => execFileSync('git', args, { cwd: directory, stdio: 'pipe' });
  const locks = ['Cargo.lock', 'examples/nested crate/Cargo.lock', 'experiments/a\nline/Cargo.lock'];
  const untracked = 'untracked/Cargo.lock';
  const bin = join(directory, 'bin');
  mkdirSync(bin);
  writeFileSync(join(bin, 'cargo'), `#!/bin/bash
[[ $# -eq 5 && $1 == audit && $2 == --file && $4 == --deny && $5 == warnings ]] || exit 2
path=${'$'}{3#"$RUNNER_TEMP/audited-source/"}
printf '%s\\0' "$path" >> "$AUDITS"
[[ "$path" != "$FAIL_LOCK" ]]
`, { mode: 0o755 });
  git('init', '-q');
  for (const lock of [...locks, untracked]) {
    const path = join(directory, lock);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, '');
  }
  git('add', '--', ...locks);
  git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture');

  const step = jobs('dependency-audit')['cargo-audit'].steps.find(({ name }) => name?.startsWith('Audit committed Cargo.lock'));
  const callLog = join(directory, 'audited');
  function audit(failLock = '') {
    writeFileSync(callLog, '');
    const result = bash(step.run, directory, {
      PATH: `${bin}:${process.env.PATH}`, AUDITS: callLog, FAIL_LOCK: failLock, RUNNER_TEMP: runnerTemp,
    });
    return { ...result, calls: readFileSync(callLog, 'utf8').split('\0').slice(0, -1) };
  }

  const passing = audit();
  assert.equal(passing.status, 0, passing.stderr);
  assert.deepEqual(passing.calls, locks);
  const rejected = audit(locks[1]);
  assert.equal(rejected.status, 1);
  assert.deepEqual(rejected.calls, locks, 'a failed audit must not hide later reports');
  rmSync(join(directory, locks[1]));
  const missing = audit();
  assert.equal(missing.status, 1);
  assert.match(missing.stdout, /::error::.*committed but not checked out/);
  assert.deepEqual(missing.calls, [locks[0], locks[2]]);
});

test('audits keep the workflow checkout and materialize the exact candidate separately', (t) => {
  const directory = fixture(t);
  const origin = join(directory, 'origin');
  const checkout = join(directory, 'checkout');
  const git = (...args) => execFileSync('git', args, { cwd: directory, encoding: 'utf8' }).trim();
  git('init', '-q', '-b', 'main', origin);
  const commit = (text) => {
    writeFileSync(join(origin, 'Cargo.lock'), text);
    git('-C', origin, 'add', 'Cargo.lock');
    git('-C', origin, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
      'commit', '-qm', text);
    return git('-C', origin, 'rev-parse', 'HEAD');
  };
  const workflowSha = commit('workflow revision');
  git('clone', '-q', '--depth=1', `file://${origin}`, checkout);
  const auditSha = commit('audited revision');
  const prepare = new URL('../scripts/prepare-audit-source.sh', import.meta.url).pathname;
  for (const [sha, expected] of [[workflowSha, 'workflow revision'], [auditSha, 'audited revision']]) {
    const runnerTemp = mkdtempSync(join(directory, 'runner-'));
    const result = spawnSync('/bin/bash', [prepare], {
      cwd: checkout, env: { ...process.env, RUNNER_TEMP: runnerTemp, AUDITED_SHA: sha, GH_TOKEN: 'fixture' },
      encoding: 'utf8',
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(git('-C', checkout, 'rev-parse', 'HEAD'), workflowSha);
    assert.equal(readFileSync(join(runnerTemp, 'audited-source', 'Cargo.lock'), 'utf8'), expected);
  }
  const audits = jobs('dependency-audit');
  for (const audit of ['cargo-audit', 'npm-audit', 'pip-audit']) {
    assert.equal(audits[audit].steps[0].with.ref, '${{ github.sha }}');
  }
});

const desktopSteps = jobs('desktop-release').build.steps;
const checksumCommand = desktopSteps.find(({ name }) => name === 'Create checksum fragment').run;
const fragmentPath = desktopSteps.find(({ name }) => name === 'Upload checksum fragment')
  .with.path.replace('${{ matrix.label }}', 'fixture');

for (const hash of ['sha256sum', 'shasum']) {
  test(`desktop checksum uses only assets with ${hash}, even in a reused directory`, (t) => {
    const directory = fixture(t);
    const bin = join(directory, 'bin');
    mkdirSync(bin);
    for (const command of [hash, 'find', 'mkdir', 'perl', 'sed', 'sort', 'xargs']) {
      const path = execFileSync('/bin/bash', ['-c', 'command -v "$1"', '_', command], { encoding: 'utf8' }).trim();
      symlinkSync(path, join(bin, command));
    }
    const env = { PATH: bin, MATRIX_LABEL: 'fixture' };
    const assets = { 'app.zip': 'first asset\n', 'nested/second asset.exe': 'second asset\n' };
    const expected = Object.entries(assets).map(([path, content]) =>
      `${createHash('sha256').update(content).digest('hex')}  ${path}`).sort();

    for (const current of [true, false]) {
      for (const stale of [true, false]) {
        const cwd = mkdtempSync(join(directory, 'assets-'));
        const dist = join(cwd, 'desktop-dist');
        mkdirSync(join(dist, 'nested'), { recursive: true });
        for (const [path, content] of Object.entries(assets)) writeFileSync(join(dist, path), content);
        if (current) {
          writeFileSync(join(dist, 'SHA256SUMS-fixture.partial'), 'old manifest');
          mkdirSync(dirname(join(cwd, fragmentPath)), { recursive: true });
          writeFileSync(join(cwd, fragmentPath), 'old manifest');
        }
        if (stale) {
          writeFileSync(join(dist, 'nested/SHA256SUMS-previous.partial'), 'previous manifest');
          writeFileSync(join(dist, 'SHA256SUMS.txt'), 'previous consolidated manifest');
        }
        const result = bash(checksumCommand, cwd, env);
        assert.equal(result.status, 0, result.stderr);
        assert.deepEqual(readFileSync(join(cwd, fragmentPath), 'utf8').trimEnd().split('\n').sort(), expected);
      }
    }

    const empty = mkdtempSync(join(directory, 'empty-'));
    mkdirSync(join(empty, 'desktop-dist'));
    writeFileSync(join(empty, 'desktop-dist/SHA256SUMS-previous.partial'), 'previous manifest');
    assert.notEqual(bash(checksumCommand, empty, env).status, 0, 'metadata alone cannot make a release');
  });
}

test('checksum fragments are uploaded separately from desktop assets', () => {
  const assets = desktopSteps.find(({ name }) => name === 'Upload packaged assets').with.path;
  assert.match(fragmentPath, /^desktop-checksums\//);
  assert.match(assets, /^!desktop-dist\/\*\*\/\*\.partial$/m);
  assert.match(assets, /^!desktop-dist\/\*\*\/SHA256SUMS\.txt$/m);
});

test('all package and desktop release writers require an explicit successful audit', () => {
  const name = 'dependency-audit';
  const pipeline = jobs('release');
  const desktop = jobs('desktop-release');
  for (const [workflow, writers] of [
    [pipeline, ['auto-release', 'manual-release', 'docker-publish', 'docker-merge-manifest']],
    [desktop, ['finalize']],
  ]) {
    assert.equal(workflow[name].uses.split(' ')[0], './.github/workflows/dependency-audit.yml');
    assert.equal(workflow[name].with['source-sha'], '${{ needs.javascript-first.outputs.tested-sha }}');
    for (const writer of writers) {
      const job = workflow[writer];
      assert.ok(job.needs.includes(name), writer);
      const condition = job.if.match(/needs\.dependency-audit\.result == 'success'/)?.[0];
      assert.ok(condition && job.if.split(/\s&&\s/).includes(condition), writer);
    }
    for (const diagnostic of ['test', 'lint', 'build']) {
      if (workflow[diagnostic]) assert.ok(!workflow[diagnostic].needs.includes(name), diagnostic);
    }
  }

  const audit = jobs(name)['audit-status'].steps[0].run;
  const allAudits = { CARGO_EXPECTED: 'success', NPM_EXPECTED: 'success', PIP_EXPECTED: 'success' };
  for (const variable of ['CARGO_RESULT', 'NPM_RESULT', 'PIP_RESULT']) {
    for (const result of ['success', 'failure', 'cancelled', 'skipped']) {
      const outcome = bash(audit, process.cwd(), {
        ...allAudits, CARGO_RESULT: 'success', NPM_RESULT: 'success', PIP_RESULT: 'success', [variable]: result,
      });
      assert.equal(outcome.status, result === 'success' ? 0 : 1, outcome.stdout + outcome.stderr);
    }
  }
  const scoped = { ...allAudits, CARGO_RESULT: 'skipped', NPM_RESULT: 'success', PIP_RESULT: 'skipped',
    CARGO_EXPECTED: 'skipped', PIP_EXPECTED: 'skipped' };
  assert.equal(bash(audit, process.cwd(), scoped).status, 0);
  assert.equal(bash(audit, process.cwd(), { ...scoped, NPM_RESULT: 'skipped' }).status, 1);
});

test('npm audits cover tracked locks, including spaces, and fail if coverage is incomplete', (t) => {
  const directory = fixture(t);
  const git = (...args) => execFileSync('git', args, { cwd: directory, stdio: 'pipe' });
  const packages = ['.github/locked package', 'experiments/more\nfiles\n'];
  const bin = join(directory, 'bin');
  mkdirSync(bin);
  writeFileSync(join(bin, 'npm'), `#!/bin/bash
[[ $# -eq 5 && $1 == audit && $2 == --package-lock-only && $3 == --ignore-scripts && $4 == --prefix ]] || exit 2
printf '%s\\0' "$5" >> "$AUDITS"
[[ "$5" != "$FAIL_PREFIX" ]]
`, { mode: 0o755 });
  git('init', '-q');
  for (const path of [...packages, 'untracked']) {
    mkdirSync(join(directory, path), { recursive: true });
    writeFileSync(join(directory, path, 'package-lock.json'), '{}');
  }
  const lockfiles = packages.map((path) => `${path}/package-lock.json`);
  const step = jobs('dependency-audit')['npm-audit'].steps.find(({ name }) => name?.startsWith('Audit committed npm'));
  const callLog = join(directory, 'audited');
  function audit(failPrefix = '') {
    writeFileSync(callLog, '');
    const result = bash(step.run, directory, {
      PATH: `${bin}:${process.env.PATH}`, AUDITS: callLog, FAIL_PREFIX: failPrefix,
    });
    return { ...result, calls: readFileSync(callLog, 'utf8').split('\0').slice(0, -1) };
  }

  assert.equal(audit().status, 1, 'an empty inventory must fail');
  git('add', '--', ...lockfiles);
  const passing = audit();
  assert.equal(passing.status, 0, passing.stderr);
  assert.deepEqual(passing.calls, packages);
  const denied = audit(packages[0]);
  assert.equal(denied.status, 1);
  assert.deepEqual(denied.calls, packages);
  rmSync(join(directory, lockfiles[0]));
  const missing = audit();
  assert.equal(missing.status, 1);
  assert.deepEqual(missing.calls, packages.slice(1));
});

test('release authentication uses opt-in and pre-commit runs before publishing', () => {
  const release = jobs('release');
  for (const writer of ['auto-release', 'manual-release']) {
    const job = release[writer];
    const auth = job.steps.find(({ id }) => id === 'crates_auth');
    assert.match(auth.if, /^vars\.CRATES_IO_TRUSTED_PUBLISHING == 'true'/);
    assert.equal(auth['continue-on-error'], undefined);
    const credential = job.steps.find(({ name }) => name === 'Verify selected publishing credential');
    assert.equal(credential.env.CARGO_REGISTRY_TOKEN, '${{ steps.crates_auth.outputs.token || secrets.CARGO_REGISTRY_TOKEN || secrets.CARGO_TOKEN }}');
    const notice = bash(credential.run.replace(/bash scripts\/preflight-credentials\.sh/, 'true'),
      process.cwd(), { CRATES_IO_TRUSTED_PUBLISHING: '' });
    assert.match(notice.stdout, /^::notice::.*registry token/);
    assert.equal(bash(credential.run.replace(/bash scripts\/preflight-credentials\.sh/, 'true'),
      process.cwd(), { CRATES_IO_TRUSTED_PUBLISHING: 'true' }).stdout, '');
    assert.ok(job.needs.includes('pre-commit'));
    assert.match(job.if, /needs\.pre-commit\.result == 'success'/);
  }
  const preCommit = release['pre-commit'];
  assert.equal(preCommit.if, undefined);
  const hooks = preCommit.steps.find(({ name }) => name === 'Run hooks on tracked files');
  assert.match(hooks.run, /pip.*--require-hashes -r requirements-dev\.txt/);
  assert.match(hooks.run, /pre-commit.*run --all-files/);
  assert.equal(hooks.env.SKIP, 'cargo-fmt,cargo-clippy,cargo-test');
});

test('large PRs select full CodeQL and Actions updates are independent', () => {
  const expression = jobs('security').codeql.env.CODEQL_ACTION_DIFF_INFORMED_QUERIES;
  assert.equal(expression, "${{ github.event_name == 'pull_request' && github.event.pull_request.changed_files >= 300 && 'false' || '' }}");
  const limit = Number(expression.match(/>= (\d+)/)[1]);
  assert.deepEqual([299, 300, 301].map(n => n >= limit), [false, true, true]);
  const updates = YAML.parse(readFileSync('.github/dependabot.yml', 'utf8')).updates;
  assert.equal(updates.find(u => u['package-ecosystem'] === 'github-actions').groups, undefined);
});

test('npm retries only transient errors and returns the last failure', (t) => {
  const cwd = fixture(t);
  const retry = join(process.cwd(), 'scripts/retry-npm.sh');
  for (const [code, success, attempts, status] of [['EAI_AGAIN', 2, 2, 0], ['EUSAGE', 0, 1, 7], ['ENETUNREACH', 0, 3, 7]]) {
    writeFileSync(join(cwd, 'calls'), '');
    const result = bash(`sleep() { :; }; export -f sleep
      bash "$RETRY" bash -c 'echo x >>calls; if [[ $(wc -l <calls) == "$SUCCESS" ]]; then exit 0; fi; echo "$CODE"; exit 7'`,
      cwd, { RETRY: retry, SUCCESS: success, CODE: code });
    assert.equal(result.status, status, result.stderr);
    assert.equal(readFileSync(join(cwd, 'calls'), 'utf8'), 'x\n'.repeat(attempts));
  }
});

test('Docker token rejection is actionable, rate limits and connection failures stay unknown', () => {
  for (const mode of ['report', 'release']) {
    for (const code of ['401', '429', '000']) {
      const result = bash(`curl() { printf '{}\\n%s' "$CODE"; }; export -f curl
        bash scripts/preflight-credentials.sh`, process.cwd(), {
        CODE: code, PREFLIGHT_MODE: mode, DOCKERHUB_IMAGE: 'test/image',
        DOCKERHUB_USERNAME: 'example', DOCKERHUB_TOKEN: 'dummy',
        CRATES_IO_TRUSTED_PUBLISHING: 'true', CRATES_PREFLIGHT_PHASE: 'availability',
        ACTIONS_ID_TOKEN_REQUEST_URL: 'example', ACTIONS_ID_TOKEN_REQUEST_TOKEN: 'dummy',
      });
      assert.equal(result.status, mode === 'report' ? 0 : 1, result.stdout);
      assert.match(result.stdout, code === '401' ? /test\/image .*401.*DOCKERHUB_USERNAME.*DOCKERHUB_TOKEN/ : /1 unknown/);
    }
  }
});

test('Pages deploy consumes the indexed attempt even on a deploy-only rerun', (t) => {
  const release = jobs('release');
  const upload = release['pages-artifact'];
  const deploy = release['deploy-docs'];
  assert.equal(upload.env.PAGES_NAME, 'github-pages-${{ github.run_id }}-${{ github.run_attempt }}');
  assert.ok(deploy.needs.includes('pages-artifact'));
  assert.equal(deploy.steps.find(s => s.id === 'deployment').with.artifact_name,
    '${{ needs.pages-artifact.outputs.artifact-name }}');
  for (const id of ['42', '43']) {
    const cwd = fixture(t);
    const result = bash(`sleep() { :; }
      gh() { if [[ -f seen ]]; then echo 42; else touch seen; fi; }
      ${upload.steps.find(s => s.id === 'visible').run}`, cwd,
      { GITHUB_OUTPUT: 'out', ARTIFACT_ID: id, PAGES_NAME: 'github-pages-1-2' });
    assert.equal(result.status, id === '42' ? 0 : 1);
    if (!result.status) assert.equal(readFileSync(join(cwd, 'out'), 'utf8'), 'name=github-pages-1-2\n');
  }
});

test('raw transport retries from an empty directory and fails closed before extraction', (t) => {
  const steps = YAML.parse(readFileSync('.github/actions/download-artifact/action.yml', 'utf8')).runs.steps;
  const [first, cleanup, last, extract] = steps.slice(-4);
  assert.equal(first['continue-on-error'], true);
  assert.equal(last.if, "steps.first.outcome == 'failure'");
  assert.equal(cleanup.if, last.if);
  assert.equal(last.uses, first.uses);
  assert.deepEqual(last.with, first.with);
  assert.equal(last.with['digest-mismatch'], 'error');
  assert.equal(last.with['skip-decompress'], true);
  assert.equal(last['continue-on-error'], undefined);
  assert.equal(extract.if, undefined);
  for (const failure of ['', 'missing ID', 'digest mismatch']) {
    const raw = fixture(t);
    const calls = [];
    const download = (step, id) => {
      calls.push(id);
      if (step === first) {
        writeFileSync(join(raw, 'partial'), 'invalid');
        throw Error('missing ID');
      }
      assert.throws(() => readFileSync(join(raw, 'partial')), { code: 'ENOENT' });
      if (failure) throw Error(failure);
      return 'archive';
    };
    const replay = () => {
      for (const step of [first, cleanup, last]) {
        if (step.run) {
          const result = bash('sleep() { :; }\n' + step.run, raw, { RAW: raw });
          assert.equal(result.status, 0);
          continue;
        }
        try {
          return download(step, 17);
        } catch (error) {
          if (!step['continue-on-error']) throw error;
        }
      }
    };
    if (failure) assert.throws(replay, { message: failure });
    else assert.equal(replay(), 'archive');
    assert.deepEqual(calls, [17, 17]);
  }
});

test('both online audits enforce findings without pipx bootstrap', () => {
  const steps = jobs('workflows').zizmor.steps;
  assert.ok(!steps.some(s => s.run?.includes('pipx')));
  const audits = steps.filter(s => s.uses === 'zizmorcore/zizmor-action@v0.9.2');
  assert.equal(audits.length, 2);
  for (const step of audits) {
    assert.equal(step['continue-on-error'], undefined);
    assert.equal(step.with.inputs, '.');
    assert.equal(step.with.config, '.github/zizmor.yml');
    assert.equal(step.with.version, '1.33.1');
    assert.equal(step.with.annotations, true);
    assert.equal(step.with['advanced-security'], false);
    assert.equal(step.with['online-audits'] ?? true, true);
  }
  assert.equal(audits[0].with['min-confidence'], 'low');
  assert.equal(audits[1]['timeout-minutes'], 10);
  assert.equal(audits[1].with.persona, 'pedantic');
  assert.equal(audits[1].with['min-severity'], 'high');
  assert.equal(audits[1].with['min-confidence'], 'high');
});

test('release preflight and desktop resolution restrict credentialed work to trusted events', () => {
  const release = jobs('release');
  const guard = release['release-preflight'].if;
  assert.match(guard, /needs\.javascript-first\.result == 'success'/);
  assert.match(guard, /tested-sha == github\.sha/);
  assert.match(guard, /github\.event\.repository\.default_branch\) &&\s*\(github.event_name == 'push' \|\|/);
  assert.match(guard, /github.event_name == 'workflow_dispatch' && github.event.inputs.release_mode == 'instant'/);
  assert.doesNotMatch(guard, /pull_request/);
  for (const name of ['release', 'desktop-release', 'javascript-first-example', 'links',
    'rerun-infrastructure-failures', 'security', 'workflows']) {
    const inventory = jobs(name);
    assert.deepEqual(inventory['pipeline-status'].needs.toSorted(),
      Object.keys(inventory).filter(job => job !== 'pipeline-status').sort(), name);
  }
  const desktop = jobs('desktop-release').resolve.if;
  for (const condition of ["conclusion == 'success'", 'head_repository.full_name == github.repository',
    'head_branch == github.event.repository.default_branch', "event == 'push'", "event == 'workflow_dispatch'"]) {
    assert.ok(desktop.includes(condition));
  }
  assert.doesNotMatch(desktop, /pull_request/);
});

test('Lychee only restores within the UTC day and saves a unique entry', () => {
  const steps = Object.values(jobs('links')).flatMap(job => job.steps ?? []);
  const cache = steps.find(s => s.id === 'cache-1').with;
  assert.match(steps.find(s => s.id === 'cache-day').run, /date -u \+%F/);
  assert.match(cache['restore-keys'], /steps\.cache-day\.outputs\.day }}-$/);
  assert.ok(cache.key.startsWith(cache['restore-keys']));
  assert.match(cache.key, /github\.run_id .*github\.run_attempt/);
  assert.match(JSON.stringify(steps), /--max-cache-age 1d/);
});

test('empty or malformed needs cannot produce a passing status', () => {
  for (const [needs, expected] of [[{}, 1], [[], 1], [{ '': { result: 'failure' } }, 1],
    [{ 'invalid.id': { result: 'success' } }, 1],
    [{ build: { result: 'success' }, optional: { result: 'skipped' } }, 0]]) {
    const result = bash('bash scripts/check-pipeline-status.sh', process.cwd(), { NEEDS_JSON: JSON.stringify(needs) });
    assert.equal(result.status, expected, result.stderr);
  }
});

test('only real, distinct image descriptors count on both published tags', () => {
  const image = (architecture, digit) => ({
    mediaType: 'application/vnd.oci.image.manifest.v1+json', size: 525,
    platform: { os: 'linux', architecture, variant: 'v8' }, digest: 'sha256:' + digit.repeat(64),
  });
  const amd = image('amd64', 'a');
  const arm = image('arm64', 'b');
  const index = manifests => JSON.stringify({ schemaVersion: 2, manifests });
  const valid = index([amd, arm]);
  const step = jobs('release')['docker-merge-manifest'].steps.find(s => s.name === 'Verify manifest platforms');
  const run = (version, latest, error = 0) => bash(`docker() {
    [[ "$*" == "buildx imagetools inspect --raw example:1" ]] && { echo "$VERSION"; return 0; }
    [[ "$*" == "buildx imagetools inspect --raw example:latest" ]] || return 2
    echo "$LATEST"; return "$ERROR"
  }
  export -f docker
  ${step.run}`, process.cwd(), { DOCKERHUB_IMAGE: 'example', RELEASE_VERSION: '1',
    VERSION: version, LATEST: latest, ERROR: String(error) });
  assert.equal(run(valid, valid).status, 0);
  assert.notEqual(run(valid, valid, 1).status, 0);
  for (const invalid of ['invalid', valid + valid, index([amd]),
    index([{ ...amd, annotations: { sourcePlatform: 'linux/arm64' } }]),
    ...[{ digest: undefined }, { digest: amd.digest }, { artifactType: 'example' },
      { mediaType: 'artifact' }, { annotations: { 'vnd.docker.reference.type': 'attestation-manifest' } }]
      .map(change => index([amd, { ...arm, ...change }]))]) {
    assert.notEqual(run(invalid, valid).status, 0);
    assert.notEqual(run(valid, invalid).status, 0);
  }
});

test('desktop release requires a direct tag or matching first parent and readable assets', (t) => {
  const cwd = fixture(t);
  const gh = join(cwd, 'gh');
  writeFileSync(gh, `#!/bin/bash
case "$*" in
  api*tags*) echo "$DIRECT" ;;
  api*commits*) echo "$PARENT" ;;
  *--json*assets*) echo "$ASSETS"; exit "$STATUS" ;;
  *) echo rust_v1.2.3 ;;
esac
`, { mode: 0o755 });
  const resolve = (env) => bash(': > "$GITHUB_OUTPUT"; bash scripts/desktop-release-resolve.sh && cat "$GITHUB_OUTPUT"', process.cwd(), {
    EVENT: 'workflow_run', WORKFLOW_RUN_HEAD_SHA: 'abc', REPO: 'example/project',
    GH_BIN: gh, STATUS: '0', PARENT: 'abc', ASSETS: 'SHA256SUMS.txt', GITHUB_OUTPUT: join(cwd, 'output'), ...env });
  assert.match(resolve({}).stdout, /should_build=true/);
  assert.match(resolve({ PARENT: 'other' }).stdout, /should_build=false/);
  assert.match(resolve({ DIRECT: 'rust_v2.0.0', PARENT: 'other' }).stdout, /tag=rust_v2.0.0\nshould_build=true/);
  assert.match(resolve({ ASSETS: 'SHA256SUMS.txt\nBUILD-PROVENANCE.txt' }).stdout, /should_build=false/);
  assert.notEqual(resolve({ STATUS: '1' }).status, 0);
});

test('only generated solver transcripts use the separate size limit', () => {
  const config = YAML.parse(readFileSync(new URL('../.pre-commit-config.yaml', import.meta.url), 'utf8'));
  const sizes = config.repos.flatMap(repo => repo.hooks)
    .filter(hook => hook.id === 'check-added-large-files');
  const limits = path => sizes.filter(hook =>
    (!hook.files || new RegExp(hook.files).test(path)) &&
    (!hook.exclude || !new RegExp(hook.exclude).test(path))
  ).map(hook => hook.args);
  const id = '01a2b43f-c9f5-72f0-8217-ed421f293149';
  const root = 'dev/log/issues/345/pulls/346/';
  const session = root + 'sessions/' + id + '/';
  for (const name of ['solve.log', 'codex-' + id + '.jsonl']) {
    assert.deepEqual(limits(session + name), [['--enforce-all', '--maxkb=5120']]);
  }
  for (const path of ['src/main.rs', root + 'solve.log', session + 'metadata.json',
    session + 'codex-00000000-0000-0000-0000-000000000000.jsonl', session + 'other.jsonl', session + 'nested/solve.log', session + 'solve.log.bak']) {
    assert.deepEqual(limits(path), [['--enforce-all']]);
  }
});
