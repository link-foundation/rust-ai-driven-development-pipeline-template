import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawnSync } from 'node:child_process';

const cli = new URL('./check-codeql-results.mjs', import.meta.url);
const run = (results = []) => ({ tool: { driver: { name: 'CodeQL' } },
  invocations: [{ executionSuccessful: true }], results });
const sarif = (...runs) => ({ version: '2.1.0', runs });
const cleanLog = '[INFO] Interpreting CodeQL query results\n';

function logFixture(directory) {
  const logs = join(directory, 'interpreter');
  mkdirSync(logs);
  writeFileSync(join(logs, 'interpret-results.log'), cleanLog);
  return logs;
}

test('SARIF gate rejects missing/invalid reports and checks every file/run/severity', () => {
  const dir = mkdtempSync(join(tmpdir(), 'codeql-results-'));
  const logs = logFixture(dir);
  const check = (expected) => {
    const result = spawnSync(process.execPath, [cli.pathname, dir, logs], { encoding: 'utf8', timeout: 5000 });
    assert.equal(result.status === 0, expected, result.stdout + result.stderr);
    return result;
  };
  const write = (value, name = 'rust.sarif') => writeFileSync(join(dir, name),
    typeof value === 'string' ? value : JSON.stringify(value));
  try {
    check(false);
    for (const invalid of ['{', {}, sarif(), sarif({}), sarif({ ...run(), results: null }),
      sarif({ ...run(), invocations: [{ executionSuccessful: false }] }),
      sarif({ ...run(), invocations: [] }), sarif({ ...run(), results: [null] })]) {
      write(invalid); check(false);
    }
    write(sarif(run())); check(true);
    for (const level of ['error', 'warning', 'note', 'none', undefined]) {
      const finding = { ruleId: 'test/rule', message: { text: 'unresolved' }, level };
      write(sarif(run(), run([finding])));
      assert.match(check(false).stderr, /test\/rule/);
      write(sarif(run([{ ...finding, suppressions: [{ kind: 'inSource' }] }]))); check(false);
      write(sarif(run([{ ...finding, baselineState: 'absent' }]))); check(true);
    }
    write(sarif(run()));
    mkdirSync(join(dir, 'nested'));
    write(sarif(run([{ ruleId: 'test/second', message: { text: 'second file' } }])), 'nested/actions.sarif');
    check(false);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('SARIF invocation diagnostics gate extraction even with no findings', { timeout: 20000 }, () => {
  const dir = mkdtempSync(join(tmpdir(), 'codeql-notifications-'));
  const logs = logFixture(dir);
  try {
    const check = (invocations) => {
      writeFileSync(join(dir, 'analysis.sarif'), JSON.stringify(sarif({ ...run(), invocations })));
      return spawnSync(process.execPath, [cli.pathname, dir, logs], { encoding: 'utf8', timeout: 5000 });
    };
    for (const field of ['toolExecutionNotifications', 'toolConfigurationNotifications']) {
      const diagnostic = { descriptor: { id: 'extract/failure' }, message: { text: 'Extraction failed' },
        locations: [{ physicalLocation: { artifactLocation: { uri: 'src/lib.rs' }, region: { startLine: 42 } } }] };
      for (const level of ['error', 'warning', undefined]) {
        const result = check([{ executionSuccessful: true },
          { executionSuccessful: true, [field]: [{ ...diagnostic, level }] }]);
        assert.equal(result.status, 1);
        assert.match(result.stderr, /extract\/failure/);
        assert.match(result.stderr, /"src\/lib.rs":"42"/);
        assert.match(result.stderr, /Extraction failed/);
      }
      for (const value of [null, {}, 'invalid', [null], [1], [{}], [{ level: 'note' }],
        [{ message: { text: 'bad level' }, level: 'unknown' }],
        [{ message: 'invalid' }], [{ message: { text: 12 } }], [{ message: { text: 'null level' }, level: null }]]) {
        const result = check([{ executionSuccessful: true, [field]: value }]);
        assert.equal(result.status, 1, JSON.stringify(value));
        assert.match(result.stderr, /Malformed SARIF notification/);
      }
      for (const level of ['note', 'none']) {
        const result = check([{ executionSuccessful: true, [field]: [{ ...diagnostic, level }] }]);
        assert.equal(result.status, 0, result.stderr);
      }
      assert.equal(check([{ executionSuccessful: true, [field]: [] }]).status, 0);
    }
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('SARIF collects malformed items, diagnostics and findings across files without workflow commands', () => {
  const dir = mkdtempSync(join(tmpdir(), 'codeql-all-problems-'));
  const logs = logFixture(dir);
  const payload = 'x\n::error title=spoof::fake\r::warning::fake';
  try {
    writeFileSync(join(dir, 'a.sarif'), '{');
    writeFileSync(join(dir, 'b.sarif'), JSON.stringify(sarif({ ...run([
      null, { ruleId: payload, level: payload, message: { text: payload },
        locations: [{ physicalLocation: { artifactLocation: { uri: payload }, region: { startLine: payload } } }] },
    ]), invocations: [{ executionSuccessful: false, toolExecutionNotifications: [null,
      { descriptor: { id: payload }, level: 'error', message: { text: 'diagnostic' } }],
      toolConfigurationNotifications: {} }] })));
    writeFileSync(join(dir, 'c.sarif'), JSON.stringify(sarif(run([
      { ruleId: 'malformed/location', message: { text: 'malformed object' },
        locations: [{ physicalLocation: { artifactLocation: { uri: { toString: null } },
          region: { startLine: { toString: null } } } }] },
      { ruleId: 'last/finding', message: { text: 'last file' } },
    ]))));
    const result = spawnSync(process.execPath, [cli.pathname, dir, logs], { encoding: 'utf8', timeout: 5000 });
    assert.equal(result.status, 1);
    for (const text of ['Invalid SARIF report', 'Malformed SARIF notification:',
      'Malformed SARIF notification array', 'Malformed SARIF result', 'diagnostic', 'last/finding',
      'Missing or unsuccessful', JSON.stringify(payload), JSON.stringify(JSON.stringify({ toString: null }))]) assert.ok(result.stderr.includes(text), text);
    assert.doesNotMatch(result.stderr, /^::/m);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('clean successful SARIF still requires interpreter evidence without errors', () => {
  const dir = mkdtempSync(join(tmpdir(), 'codeql-interpreter-'));
  const logs = join(dir, 'interpreter');
  const check = (expected, diagnostic) => {
    const result = spawnSync(process.execPath, [cli.pathname, dir, logs], { encoding: 'utf8', timeout: 5000 });
    assert.equal(result.status, expected, result.stdout + result.stderr);
    if (diagnostic) assert.match(result.stderr, diagnostic);
    return result;
  };
  try {
    writeFileSync(join(dir, 'actions.sarif'), JSON.stringify(sarif(run())));
    check(1, /No CodeQL interpreter logs/);
    mkdirSync(logs);
    check(1, /No CodeQL interpreter logs/);
    const file = join(logs, 'database-interpret-results.log');
    writeFileSync(file, '');
    check(1, /Empty CodeQL interpreter log/);
    writeFileSync(file, cleanLog);
    check(0);

    const exportError = 'ERROR: While processing path-problem rule actions/cache-poisoning/poisonable-step, got end node that does not appear in graph: Run Step.';
    writeFileSync(join(logs, 'second.log'), [
      cleanLog.trimEnd(), exportError, '[2026-12-04 15:55:19] [ERROR] CLI export failed.',
      '2026-12-04T15:55:19Z [error] CLI export failed again.',
      '::error::an untrusted diagnostic line',
    ].join('\n'));
    const result = check(1, /second\.log":2:.*got end node that does not appear in graph: Run Step\./);
    assert.match(result.stderr, /second\.log":3:.*CLI export failed/);
    assert.match(result.stderr, /second\.log":4:.*CLI export failed again/);
    assert.doesNotMatch(result.stderr, /^::/m);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('only locationless internal Rust counts bypass the default warning', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'codeql-rust-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const logs = logFixture(dir);
  const check = (report, ok) => {
    writeFileSync(join(dir, 'rust.sarif'), JSON.stringify(sarif(report)));
    const result = spawnSync(process.execPath, [cli.pathname, dir, logs], { encoding: 'utf8', timeout: 5000 });
    assert.equal(result.status, ok ? 0 : 1, result.stdout + result.stderr);
    if (ok) assert.match(result.stdout, /Rust internal counter/);
  };
  const report = run();
  const invocation = report.invocations[0];
  for (const [kind, text] of [
    ['type-inference', 'Non-unique certain type information'],
    ['ast', 'Missing toString'], ['data-flow', 'Node should have one toString'],
  ]) {
    const id = `rust/diagnostics/${kind}-consistency-counts`;
    const descriptor = kind === 'type-inference' ? { id } : { id, index: kind === 'ast' ? 1 : 6, toolComponent: { index: 1 } };
    const item = { descriptor, message: { text } };
    for (const extra of [{}, { level: 'warning' }, { level: 'error' }, { locations: [{}] },
      { message: { text: 'Extraction failed' } }]) {
      invocation.toolExecutionNotifications = [{ ...item, ...extra }];
      check(report, !Object.keys(extra).length);
    }
    invocation.toolExecutionNotifications = [];
    invocation.toolConfigurationNotifications = [item];
    check(report, false);
    delete invocation.toolConfigurationNotifications;
    check({ ...report, results: [{ ruleId: id, message: { text } }] }, false);
  }
  const metric = (text, value) => ({ ruleId: 'rust/summary/summary-statistics', message: { text }, value });
  const errors = metric('Files extracted - with errors', 0);
  report.properties = { metricResults: [metric('Files extracted - without errors', 184), errors] };
  const id = 'rust/diagnostics/cfg-consistency-counts';
  const pack = { name: 'codeql/rust-queries', notifications: [{ id, properties: { kind: 'diagnostic' } }] };
  report.tool.extensions = [pack];
  const item = { descriptor: { id, index: 0, toolComponent: { index: 0 } }, message: { text: 'Internal count' } };
  invocation.toolExecutionNotifications = [item];
  check(report, true);
  errors.value = 1;
  check(report, false);
  errors.value = 0;
  pack.name = 'other';
  check(report, false);
  pack.name = 'codeql/rust-queries';
  item.descriptor.index = 1;
  check(report, false);
});
