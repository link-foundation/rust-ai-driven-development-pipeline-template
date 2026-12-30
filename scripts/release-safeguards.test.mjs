import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdtempSync, rmSync } from 'node:fs';
import { execFileSync, spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const release = readFileSync('.github/workflows/release.yml', 'utf8');
const job = (name) => release.split(`\n  ${name}:\n`)[1].split(/^  [\w-]+:/m)[0];

test('both writers depend on the locked package build', () => {
  assert.match(job('build'), /^        run: rust-script scripts\/check-crate-size\.rs --verify$/m);
  for (const name of ['auto-release', 'manual-release']) {
    assert.match(job(name), /needs: \[.*\bbuild\b/);
  }
});

test('portable macOS tests rotate only on bot attempts two and three', () => {
  const matrix = job('test');
  assert.match(matrix, /matrix.os == 'macos-26' && github.triggering_actor == 'github-actions\[bot\]' &&/);
  assert.match(matrix, /github.run_attempt == '2' && 'macos-26-intel' \|\|\s+github.run_attempt == '3' && 'macos-15-intel'\) \|\| matrix.os/);
  assert.equal(matrix.match(/cargo-test-deps-\$\{\{ runner.arch }}/g)?.length, 2);
  assert.doesNotMatch(readFileSync('.github/workflows/desktop-release.yml', 'utf8'), /github.triggering_actor/);
});

test('trusted channel is installed before metadata and both Cargo audits', () => {
  const audit = readFileSync('.github/workflows/dependency-audit.yml', 'utf8').split('\n  npm-audit:')[0];
  assert.match(audit, /RUSTUP_AUTO_INSTALL: '0'/);
  const pin = release.match(/dtolnay\/rust-toolchain@[a-f0-9]{40}/)[0];
  let previous = -1;
  for (const step of ['ref: ${{ github.sha }}', 'prepare-audit-source.sh', 'open("rust-toolchain.toml"', pin,
    'toolchain: ${{ steps.rust.outputs.channel }}', 'cargo-audit@', 'cargo metadata --locked',
    'scripts/audit-script-dependencies.py', 'cargo audit --file']) {
    const index = audit.indexOf(step);
    assert.ok(index > previous, step);
    previous = index;
  }
});

test('isolated Codecov trust rejects rotation and leaves signature validation enabled', {
  skip: process.platform !== 'linux', timeout: 30000,
}, (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'signer-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = { ...process.env, GNUPGHOME: dir, RUNNER_TEMP: dir, GITHUB_OUTPUT: join(dir, 'output'),
    PATH: dir + ':' + process.env.PATH };
  const run = (args, home = dir) => spawnSync('gpg', ['--batch', ...args], {
    env: { ...env, GNUPGHOME: home }, cwd: dir, encoding: 'utf8', timeout: 5000,
  });
  const gpg = (args, home) => {
    const result = run(args, home);
    assert.equal(result.status, 0, result.stderr);
    return result.stdout;
  };
  const script = readFileSync('scripts/prepare-codecov-trust.sh', 'utf8');
  const pinned = '27034E7FDB850E0BBC2C62FF806BB28AED779869';
  assert.ok(script.includes(pinned));
  writeFileSync(join(dir, 'curl'), '#!/bin/bash\ncp "$RUNNER_TEMP/key" "${!#}"\n', { mode: 0o755 });
  gpg(['--passphrase', '', '--quick-gen-key', 'Fixture <test@example.invalid>', 'ed25519', 'sign', '1d']);
  const key = gpg(['--armor', '--export']);
  writeFileSync(join(dir, 'key'), key);
  const fingerprint = gpg(['--with-colons', '--list-keys']).match(/^fpr:+([A-F0-9]+):/m)[1];
  assert.throws(() => execFileSync('bash', ['-c', script], { env, stdio: 'pipe' }), /Unexpected Codecov signer/);
  execFileSync('bash', ['-c', script.replace(pinned, fingerprint)], { env, stdio: 'pipe' });
  const home = readFileSync(env.GITHUB_OUTPUT, 'utf8').trim().slice(5);
  assert.ok(home.startsWith(dir + '/codecov-gpg.'));
  gpg(['--no-default-keyring', '--import', 'key'], home);
  writeFileSync(join(dir, 'sums'), 'original');
  gpg(['--detach-sign', 'sums']);
  const verify = ['--status-fd=1', '--verify', 'sums.sig', 'sums'];
  assert.match(gpg(verify, home), /TRUST_ULTIMATE/);
  writeFileSync(join(dir, 'sums'), 'changed');
  assert.equal(run(verify, home).status, 1);
  assert.equal(release.match(/GNUPGHOME:/g)?.length, 1);
  assert.match(job('coverage'), /Upload coverage to Codecov\s+env:\s+GNUPGHOME: \$\{\{ steps.codecov-trust.outputs.home }}/);
  assert.doesNotMatch(job('coverage'), /skip_validation|use_pypi|\bbinary:/);
});
