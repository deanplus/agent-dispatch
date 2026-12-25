import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  AGY_READ_ONLY_SETTINGS,
  AGY_UNRESTRICTED_SETTINGS,
  DEFAULT_REPORT_PLACEHOLDER,
  buildCliCommand,
  runCliCommand,
} from '../skills/agent-dispatch/scripts/local_cli_transport.mts';

const transportScript = fileURLToPath(
  new URL('../skills/agent-dispatch/scripts/local_cli_transport.mts', import.meta.url)
);
const SESSION_ID = '22222222-2222-4222-8222-222222222222';
const SAMPLE_BODY = '  verified report body\nline two\n';

const STUB_CODE = `#!/usr/bin/env node
const fs = require('node:fs');
const args = process.argv.slice(2);
const emit = (v) => process.stdout.write(JSON.stringify(v) + '\\n');
const scenario = process.env.SCENARIO || 'ok';
const id = '${SESSION_ID}';
if (process.env.RECORD) {
  fs.appendFileSync(process.env.RECORD, JSON.stringify({ cwd: process.cwd(), args }) + '\\n');
}
if (scenario === 'nonzero') process.stderr.write('secret stderr line\\n');
const body =
  scenario === 'blank' ? '   \\n\\t ' :
  scenario === 'null-body' ? null :
  scenario === 'obj-body' ? { secret: 'do not leak' } :
  ${JSON.stringify(SAMPLE_BODY)};

if (args[0] === 'exec') {
  emit({ type: 'thread.started', thread_id: scenario === 'mismatch' ? 'wrong-id' : id });
  if (scenario === 'malformed') process.stdout.write('not-json\\n');
  if (scenario !== 'missing-report') {
    const idx = args.indexOf('--output-last-message');
    if (idx !== -1 && typeof body === 'string') fs.writeFileSync(args[idx + 1], body);
  }
  if (scenario === 'turn-failed') {
    emit({ type: 'turn.failed' });
  } else if (scenario === 'trailing-event') {
    emit({ type: 'turn.completed' });
    emit({ type: 'item.completed' });
  } else if (scenario !== 'missing-terminal') {
    emit({ type: 'turn.completed' });
  }
} else {
  emit({ event: 'init', conversation_id: scenario === 'mismatch' ? 'wrong-id' : id, init: { model: 'gemini-4-neon-low' } });
  if (scenario === 'malformed') process.stdout.write('not-json\\n');
  if (scenario === 'error-event') {
    emit({ event: 'error', message: 'secret error' });
    emit({ event: 'result', result: { status: 'SUCCESS', conversation_id: id, response: body } });
  } else if (scenario === 'result-error') {
    emit({ event: 'result', result: { status: 'ERROR', conversation_id: id, response: '' } });
  } else if (scenario === 'trailing-event') {
    emit({ event: 'result', result: { status: 'SUCCESS', conversation_id: id, response: body } });
    emit({ event: 'step_update' });
  } else if (scenario !== 'missing-terminal') {
    emit({ event: 'result', result: { status: 'SUCCESS', conversation_id: id, response: body } });
  }
}
if (scenario === 'nonzero') process.exitCode = 7;
`;

function makeSandbox(t) {
  const dir = mkdtempSync(join(tmpdir(), 'local-cli-transport-test-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const binDir = join(dir, 'bin');
  const workDir = join(dir, 'work');
  const recordFile = join(dir, 'calls.jsonl');
  mkdirSync(binDir);
  mkdirSync(workDir);
  for (const bin of ['agy', 'codex']) {
    writeFileSync(join(binDir, bin), STUB_CODE, { mode: 0o700 });
  }
  const origPath = process.env.PATH;
  const origRecord = process.env.RECORD;
  const origScenario = process.env.SCENARIO;
  t.after(() => {
    process.env.PATH = origPath;
    if (origRecord === undefined) delete process.env.RECORD;
    else process.env.RECORD = origRecord;
    if (origScenario === undefined) delete process.env.SCENARIO;
    else process.env.SCENARIO = origScenario;
  });
  return {
    dir,
    binDir,
    workDir,
    recordFile,
    setEnv(scenario = 'ok') {
      process.env.PATH = `${binDir}:${origPath}`;
      process.env.RECORD = recordFile;
      process.env.SCENARIO = scenario;
    },
    launches() {
      return existsSync(recordFile)
        ? readFileSync(recordFile, 'utf8').trim().split('\n').map((l) => JSON.parse(l))
        : [];
    },
  };
}

test('buildCliCommand defaults to read-only, enforces fail-closed codex read-only, and orders resume flags', () => {
  const agyRo = buildCliCommand({
    agent: 'agy_cli',
    prompt: 'inspect file',
    model: 'gemini-4-neon-low',
    effort: 'low',
    resume: SESSION_ID,
  });
  assert.deepEqual(agyRo, [
    'agy',
    '--conversation',
    SESSION_ID,
    '--model',
    'gemini-4-neon-low',
    '--effort',
    'low',
    '--mode',
    'plan',
    '--sandbox',
    '--settings',
    AGY_READ_ONLY_SETTINGS,
    '--output-format',
    'stream-json',
    '-p',
    'inspect file',
  ]);
  assert.ok(!agyRo.includes('--dangerously-skip-permissions'));
  const parsedDeny = JSON.parse(AGY_READ_ONLY_SETTINGS).permissions.deny;
  assert.ok(parsedDeny.includes('write_file(*)') && parsedDeny.includes('edit_file(*)') && parsedDeny.includes('command(*)'));

  const agyUnrestricted = buildCliCommand({
    agent: 'agy_cli',
    prompt: 'review code',
    permissionProfile: 'unrestricted',
    model: 'gemini-4-neon-medium',
    effort: 'medium',
  });
  assert.deepEqual(agyUnrestricted, [
    'agy',
    '--model',
    'gemini-4-neon-medium',
    '--effort',
    'medium',
    '--mode',
    'accept-edits',
    '--dangerously-skip-permissions',
    '--settings',
    AGY_UNRESTRICTED_SETTINGS,
    '--output-format',
    'stream-json',
    '-p',
    'review code',
  ]);

  // codex_cli read-only MUST fail closed (fresh and resumed)
  assert.throws(
    () => buildCliCommand({ agent: 'codex_cli', prompt: 'inspect' }),
    /fail-closed/
  );
  assert.throws(
    () => buildCliCommand({ agent: 'codex_cli', prompt: 'inspect', permissionProfile: 'read-only', resume: SESSION_ID }),
    /fail-closed/
  );

  // codex_cli unrestricted places global flags strictly before `resume <uuid>`
  const codexUnrestricted = buildCliCommand({
    agent: 'codex_cli',
    prompt: 'review delta',
    permissionProfile: 'unrestricted',
    model: 'gpt-6.3-astra',
    effort: 'medium',
    nonGit: true,
    resume: SESSION_ID,
  });
  assert.deepEqual(codexUnrestricted, [
    'codex',
    'exec',
    '--model',
    'gpt-6.3-astra',
    '-c',
    'model_reasoning_effort="medium"',
    '-c',
    'web_search="live"',
    '--dangerously-bypass-approvals-and-sandbox',
    '--json',
    '--output-last-message',
    DEFAULT_REPORT_PLACEHOLDER,
    '--skip-git-repo-check',
    'resume',
    SESSION_ID,
    'review delta',
  ]);
});

test('runCliCommand prevents expectedCommand from bypassing permissionProfile', async (t) => {
  const sb = makeSandbox(t);
  sb.setEnv('ok');
  const unrestrictedCmd = buildCliCommand({
    agent: 'agy_cli',
    prompt: 'hello',
    permissionProfile: 'unrestricted',
  });
  await assert.rejects(
    () =>
      runCliCommand({
        agent: 'agy_cli',
        prompt: 'hello',
        permissionProfile: 'read-only',
        cwd: sb.workDir,
        expectedCommand: unrestrictedCmd,
      }),
    /不一致/
  );
  assert.deepEqual(sb.launches(), []);
});

test('runCliCommand executes agy_cli and codex_cli cleanly and handles resume/profile switch', async (t) => {
  const sb = makeSandbox(t);
  sb.setEnv('ok');
  const started = [];
  const r1 = await runCliCommand({
    agent: 'agy_cli',
    prompt: 'check repo',
    cwd: sb.workDir,
    onStarted: (info) => started.push(info),
  });
  assert.equal(r1.ok, true);
  assert.equal(r1.session, SESSION_ID);
  assert.equal(r1.reportedModel, 'gemini-4-neon-low');
  assert.equal(readFileSync(r1.reportPath, 'utf8'), SAMPLE_BODY);
  assert.equal(started.length, 1);

  // Resume agy_cli switching from unrestricted -> read-only
  const r2 = await runCliCommand({
    agent: 'agy_cli',
    prompt: 'follow up read-only',
    permissionProfile: 'read-only',
    resume: SESSION_ID,
    cwd: sb.workDir,
  });
  assert.equal(r2.ok, true);
  assert.equal(r2.session, SESSION_ID);
  assert.notEqual(r2.reportPath, r1.reportPath);

  // codex_cli unrestricted resume
  const expectedCodex = buildCliCommand({
    agent: 'codex_cli',
    prompt: 'review patch',
    permissionProfile: 'unrestricted',
    resume: SESSION_ID,
  });
  const r3 = await runCliCommand({
    agent: 'codex_cli',
    prompt: 'review patch',
    permissionProfile: 'unrestricted',
    resume: SESSION_ID,
    cwd: sb.workDir,
    expectedCommand: expectedCodex,
  });
  assert.equal(r3.ok, true);
  assert.equal(r3.session, SESSION_ID);
  assert.equal(readFileSync(r3.reportPath, 'utf8'), SAMPLE_BODY);
  const lastLaunch = sb.launches().at(-1);
  assert.equal(lastLaunch.args[lastLaunch.args.indexOf('--output-last-message') + 1], r3.reportPath);
});

test('runCliCommand returns bounded structured diagnostics without leaking stderr or payloads on failure', async (t) => {
  const sb = makeSandbox(t);
  for (const [agent, perm, scenario, expectTerminal] of [
    ['agy_cli', 'read-only', 'nonzero', 'success'],
    ['agy_cli', 'read-only', 'malformed', 'success'],
    ['agy_cli', 'read-only', 'missing-terminal', 'missing'],
    ['agy_cli', 'read-only', 'result-error', 'failure'],
    ['agy_cli', 'read-only', 'error-event', 'success'],
    ['agy_cli', 'read-only', 'trailing-event', 'success'],
    ['agy_cli', 'read-only', 'mismatch', 'success'],
    ['agy_cli', 'read-only', 'blank', 'success'],
    ['agy_cli', 'read-only', 'null-body', 'success'],
    ['agy_cli', 'read-only', 'obj-body', 'success'],
    ['codex_cli', 'unrestricted', 'nonzero', 'success'],
    ['codex_cli', 'unrestricted', 'turn-failed', 'failure'],
    ['codex_cli', 'unrestricted', 'missing-report', 'success'],
    ['codex_cli', 'unrestricted', 'trailing-event', 'success'],
    ['codex_cli', 'unrestricted', 'mismatch', 'success'],
  ]) {
    sb.setEnv(scenario);
    const res = await runCliCommand({
      agent,
      prompt: 'test',
      permissionProfile: perm,
      resume: scenario === 'mismatch' ? SESSION_ID : undefined,
      cwd: sb.workDir,
    });
    assert.equal(res.ok, false, `${agent}:${scenario} should fail`);
    assert.equal(res.retry, false);
    assert.equal(res.diagnostic.terminal, expectTerminal);
    const serialized = JSON.stringify(res);
    assert.doesNotMatch(serialized, /secret stderr line|do not leak|secret error/);
  }
});

test('standalone CLI send defaults to read-only for agy_cli and fails closed for codex_cli read-only', (t) => {
  const sb = makeSandbox(t);
  const promptFile = join(sb.dir, 'prompt.txt');
  writeFileSync(promptFile, 'Summarize the workspace safely.');
  const env = { ...process.env, PATH: `${sb.binDir}:${process.env.PATH}`, RECORD: sb.recordFile, SCENARIO: 'ok' };

  const okRun = spawnSync(
    process.execPath,
    ['--experimental-strip-types', transportScript, 'send', '--to', 'agy_cli', '--cwd', sb.workDir, '--prompt-file', promptFile],
    { env, encoding: 'utf8', timeout: 10000 }
  );
  assert.equal(okRun.status, 0, okRun.stdout + okRun.stderr);
  const events = okRun.stdout.trim().split('\n').map((l) => JSON.parse(l));
  assert.equal(events[0].event, 'started');
  assert.equal(events[1].event, 'received');
  assert.equal(events[1].permission, 'read-only');
  assert.equal(readFileSync(events[1].reportPath, 'utf8'), SAMPLE_BODY);

  // Default codex_cli send uses read-only and must fail closed without launching codex
  const launchesBefore = sb.launches().length;
  const blockedCodex = spawnSync(
    process.execPath,
    ['--experimental-strip-types', transportScript, 'send', '--to', 'codex_cli', '--cwd', sb.workDir, '--prompt-file', promptFile],
    { env, encoding: 'utf8', timeout: 10000 }
  );
  assert.equal(blockedCodex.status, 1);
  assert.match(JSON.parse(blockedCodex.stdout).error, /fail-closed/);
  assert.equal(sb.launches().length, launchesBefore);
});
