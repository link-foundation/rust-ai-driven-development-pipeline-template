#!/usr/bin/env node
// Git is the inventory: force-added evidence must be scanned even when ignored.
import { execFileSync } from 'node:child_process';
import { lstatSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gunzipSync } from 'node:zlib';

const preset = '@secretlint/secretlint-rule-preset-recommend';
export const MAX_ARCHIVE_BYTES = 128 * 1024 * 1024;

export async function checkSecrets(root = process.cwd()) {
  root = execFileSync('git', ['rev-parse', '--show-toplevel'], { cwd: root, encoding: 'utf8' }).trim();
  const files = execFileSync('git', ['ls-files', '-z'], { cwd: root, encoding: 'utf8' })
    .split('\0').filter(Boolean);
  if (!files.length) throw new Error('No tracked files; secrets scan did not run');

  // Load the core API and the built-in rules through the locked tool package.
  const { lintSource, getBuiltinRule, createFileSourceReader, createRawSourceFromBytes } =
    await import('../secretlint/engine.mjs');
  const rawConfig = JSON.parse(readFileSync(resolve(root, '.secretlintrc.json'), 'utf8'));
  if (!rawConfig.rules?.some(({ id, disabled }) => id === preset && !disabled)) {
    throw new Error('Secretlint configuration must enable the recommended preset');
  }
  const config = {
    rules: rawConfig.rules.map((entry) => {
      const rule = getBuiltinRule(entry.id);
      if (!rule) throw new Error(`Unknown built-in Secretlint rule: ${entry.id}`);
      // Secretlint 15 masks pattern names too. Keep the diagnostic category visible.
      const patterns = entry.options?.patterns;
      const id = entry.id === '@secretlint/secretlint-rule-pattern' && patterns?.length === 1
        ? patterns[0].name : entry.id;
      return { ...entry, id, rule };
    }),
  };
  const readSource = createFileSourceReader();
  let findings = 0;
  // Refuse links/submodules/missing paths rather than silently skipping evidence.
  for (const file of files) {
    if (!lstatSync(resolve(root, file)).isFile()) throw new Error(`Not a regular tracked file: ${file}`);
  }
  for (const file of files) {
    const path = resolve(root, file);
    const compressed = /\.gz$/i.test(file);
    let source;
    if (compressed) {
      // Bound both compressed input and inflated output; process one archive at a time.
      if (lstatSync(path).size > MAX_ARCHIVE_BYTES) throw new Error(`Archive too large: ${file}`);
      try {
        const bytes = gunzipSync(readFileSync(path), { maxOutputLength: MAX_ARCHIVE_BYTES });
        source = createRawSourceFromBytes(path.slice(0, -3), bytes);
      } catch (error) {
        throw new Error(`Cannot scan compressed evidence ${file}: ${error.message}`);
      }
    } else {
      source = readSource(path);
    }
    const result = await lintSource({
      source, options: { config, maskSecrets: true, noPhysicFilePath: compressed },
    });
    for (const { ruleId, loc, message } of result.messages) {
      console.log(`${JSON.stringify(file)}:${loc.start.line}:${loc.start.column} ${ruleId} ${JSON.stringify(message)}`);
      findings += 1;
    }
  }
  if (findings) throw new Error(`Secretlint found ${findings} potential credential(s)`);
  console.log(`Secrets scan: ${files.length} tracked files checked`);
  return files.length;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === resolve(process.argv[1])) {
  try { await checkSecrets(); } catch (error) { console.error(error.message); process.exitCode = 1; }
}
