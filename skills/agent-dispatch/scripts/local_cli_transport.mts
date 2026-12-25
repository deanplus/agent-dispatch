#!/usr/bin/env node
// Host-local synchronous CLI transport for agent-dispatch (agy_cli / codex_cli).
// Handles command building, permission-profile binding, process execution,
// JSONL stream parsing, strict native UUID resume, 0600 private output files,
// and bounded diagnostics ONLY. Contains zero review policy or Git logic.

import { execFileSync, spawn } from 'node:child_process';
import {
  closeSync,
  constants,
  existsSync,
  fchmodSync,
  fstatSync,
  lstatSync,
  mkdtempSync,
  openSync,
  readFileSync,
  realpathSync,
  statSync,
  writeSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

export type LocalCliAgent = 'agy_cli' | 'codex_cli';
export type PermissionProfile = 'read-only' | 'unrestricted';

export type BuildCommandOptions = {
  agent: LocalCliAgent;
  prompt: string;
  permissionProfile?: PermissionProfile;
  model?: string;
  effort?: string;
  resume?: string;
  nonGit?: boolean;
  reportPlaceholder?: string;
};

export type RunCommandOptions = BuildCommandOptions & {
  cwd: string;
  expectedCommand?: string[];
  reportDirPrefix?: string;
  onStarted?: (info: { session: string; reportedModel: string | null }) => void;
};

export type CliDiagnostic = {
  exitCode: number | null;
  signal: NodeJS.Signals | null;
  terminal: 'missing' | 'success' | 'failure';
  responseType: string;
  responseBytes: number | null;
  problems: string[];
};

export type RunCommandResult =
  | {
      ok: true;
      session: string;
      reportedModel: string | null;
      cliVersion: string | null;
      reportPath: string;
      reportDir: string;
      responseBytes: number;
    }
  | {
      ok: false;
      error: string;
      session: string | null;
      cliVersion: string | null;
      reportDir: string;
      diagnostic: CliDiagnostic;
      retry: false;
    };

export const DEFAULT_REPORT_PLACEHOLDER = '<private-report>';
export const RE_NATIVE_UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

// Only agy versions with empirically verified write-denial (write_file, edit_file,
// run_command actively denied across fresh, resumed read-only, and read-only resume
// of a previously unrestricted session) are permitted in read-only mode.
export const VERIFIED_AGY_READ_ONLY_VERSIONS = new Set(['1.6.4']);

export const AGY_READ_ONLY_SETTINGS = JSON.stringify({
  enableTerminalSandbox: true,
  allowNonWorkspaceAccess: false,
  permissions: {
    deny: [
      'write_file(*)',
      'edit_file(*)',
      'command(*)',
      'unsandboxed(*)',
      'mcp(*)',
      'subagent(*)',
    ],
  },
});

export const AGY_UNRESTRICTED_SETTINGS = JSON.stringify({
  enableTerminalSandbox: false,
  allowNonWorkspaceAccess: true,
});

function check(ok: unknown, message: string): asserts ok {
  if (!ok) throw new Error(message);
}

function checkOptionalToken(value: string | undefined, name: string): string | undefined {
  if (value === undefined) return undefined;
  check(typeof value === 'string' && value.trim().length > 0, `参数 ${name} 不能为空`);
  return value.trim();
}

function checkOptionalUuid(value: string | undefined): string | undefined {
  const token = checkOptionalToken(value, 'resume');
  if (token === undefined) return undefined;
  check(RE_NATIVE_UUID.test(token), 'resume 需填写精确原生会话 UUID');
  return token;
}

function verifyAgyReadOnlyVersion(): string {
  let version = '';
  try {
    version = execFileSync('agy', ['--version'], {
      encoding: 'utf8',
      timeout: 5000,
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
  } catch {
    throw new Error('无法探测本机 agy 版本，read-only 档位 fail-closed 拒绝启动');
  }
  check(
    VERIFIED_AGY_READ_ONLY_VERSIONS.has(version),
    `本机 agy 版本 ${version || '<unknown>'} 尚未通过 read-only 对抗写入拦截实测（已验证版本：${[...VERIFIED_AGY_READ_ONLY_VERSIONS].join(', ')}），fail-closed 拒绝启动`
  );
  return version;
}

function writePrivateReport(reportPath: string, content: string): void {
  const fd = openSync(reportPath, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | constants.O_NOFOLLOW, 0o600);
  try {
    fchmodSync(fd, 0o600);
    const buf = Buffer.from(content, 'utf8');
    let offset = 0;
    while (offset < buf.length) {
      offset += writeSync(fd, buf, offset, buf.length - offset);
    }
  } finally {
    closeSync(fd);
  }
}

function tightenPrivateRegularFile(reportPath: string): { present: boolean; safe: boolean } {
  const st = lstatSync(reportPath, { throwIfNoEntry: false });
  if (!st) return { present: false, safe: true };
  if (!st.isFile() || st.nlink !== 1) return { present: true, safe: false };
  const fd = openSync(reportPath, constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    const fst = fstatSync(fd);
    if (!fst.isFile() || fst.dev !== st.dev || fst.ino !== st.ino || fst.nlink !== 1) {
      return { present: true, safe: false };
    }
    fchmodSync(fd, 0o600);
    return { present: true, safe: true };
  } finally {
    closeSync(fd);
  }
}

function readAndSecureReport(reportPath: string): { status: 'missing' | 'unsafe' | 'ok'; content?: string } {
  const st = lstatSync(reportPath, { throwIfNoEntry: false });
  if (!st) return { status: 'missing' };
  if (!st.isFile() || st.nlink !== 1) return { status: 'unsafe' };
  let fd: number;
  try {
    fd = openSync(reportPath, constants.O_RDONLY | constants.O_NOFOLLOW);
  } catch (error) {
    const code = (error as NodeJS.ErrnoException)?.code;
    return code === 'ENOENT' ? { status: 'missing' } : { status: 'unsafe' };
  }
  try {
    const fst = fstatSync(fd);
    if (!fst.isFile() || fst.dev !== st.dev || fst.ino !== st.ino || fst.nlink !== 1) {
      return { status: 'unsafe' };
    }
    fchmodSync(fd, 0o600);
    const content = readFileSync(fd, 'utf8');
    return { status: 'ok', content };
  } finally {
    closeSync(fd);
  }
}

export function buildCliCommand(options: BuildCommandOptions): string[] {
  const { agent, prompt, nonGit = false } = options;
  check(agent === 'agy_cli' || agent === 'codex_cli', `不支持的本地 CLI 目标：${String(agent)}`);
  check(typeof prompt === 'string' && prompt.trim().length > 0, 'prompt 不能为空');

  const profile: PermissionProfile = options.permissionProfile ?? 'read-only';
  check(
    profile === 'read-only' || profile === 'unrestricted',
    `不支持的权限档位：${String(profile)}`
  );

  const model = checkOptionalToken(options.model, 'model');
  const effort = checkOptionalToken(options.effort, 'effort');
  const resume = checkOptionalUuid(options.resume);
  const placeholder = checkOptionalToken(options.reportPlaceholder, 'reportPlaceholder') ?? DEFAULT_REPORT_PLACEHOLDER;

  if (agent === 'agy_cli') {
    if (profile === 'read-only') {
      return [
        'agy',
        ...(resume ? ['--conversation', resume] : []),
        ...(model ? ['--model', model] : []),
        ...(effort ? ['--effort', effort] : []),
        '--mode',
        'plan',
        '--sandbox',
        '--settings',
        AGY_READ_ONLY_SETTINGS,
        '--output-format',
        'stream-json',
        '-p',
        prompt,
      ];
    }
    return [
      'agy',
      ...(resume ? ['--conversation', resume] : []),
      ...(model ? ['--model', model] : []),
      ...(effort ? ['--effort', effort] : []),
      '--mode',
      // Auto mode enables terminal sandboxing by default.
      'accept-edits',
      '--dangerously-skip-permissions',
      '--settings',
      AGY_UNRESTRICTED_SETTINGS,
      '--output-format',
      'stream-json',
      '-p',
      prompt,
    ];
  }

  // codex_cli: fail closed on read-only until live adversarial write-denial
  // verification succeeds for both fresh and resumed sessions (including resuming
  // a previously unrestricted session).
  if (profile === 'read-only') {
    throw new Error(
      'codex_cli read-only 档位已 fail-closed 禁用：尚未完成新建与续接（含续接原 unrestricted 会话）的真实对抗写入拦截实测，禁止假定只读生效'
    );
  }

  return [
    'codex',
    'exec',
    ...(model ? ['--model', model] : []),
    ...(effort ? ['-c', `model_reasoning_effort="${effort}"`] : []),
    // The root --search flag is not forwarded to codex exec (including resume).
    '-c',
    'web_search="live"',
    '--dangerously-bypass-approvals-and-sandbox',
    '--json',
    '--output-last-message',
    placeholder,
    ...(nonGit ? ['--skip-git-repo-check'] : []),
    ...(resume ? ['resume', resume] : []),
    prompt,
  ];
}

export async function runCliCommand(options: RunCommandOptions): Promise<RunCommandResult> {
  check(typeof options.cwd === 'string' && options.cwd.trim().length > 0, 'cwd 不能为空');
  const cwdStat = statSync(options.cwd, { throwIfNoEntry: false });
  check(cwdStat?.isDirectory(), `cwd 不存在或不是目录：${options.cwd}`);

  const profile: PermissionProfile = options.permissionProfile ?? 'read-only';
  // Always rebuild authoritative argv from structured options + permissionProfile so
  // precomputed commands can never bypass permission-profile enforcement.
  const authoritative = buildCliCommand(options);
  if (options.expectedCommand !== undefined) {
    const expected = options.expectedCommand;
    const same =
      Array.isArray(expected) &&
      expected.length === authoritative.length &&
      expected.every((value, index) => value === authoritative[index]);
    check(same, '预计算命令与当前权限档位/参数重建结果不一致，拒绝执行');
  }

  let cliVersion: string | null = null;
  if (options.agent === 'agy_cli' && profile === 'read-only') {
    cliVersion = verifyAgyReadOnlyVersion();
  }

  const placeholder =
    checkOptionalToken(options.reportPlaceholder, 'reportPlaceholder') ?? DEFAULT_REPORT_PLACEHOLDER;
  const reportDir = mkdtempSync(join(tmpdir(), options.reportDirPrefix ?? 'agent-dispatch-cli-'));
  const reportPath = join(reportDir, 'review.md');
  const [cli, ...args] = authoritative;
  const gemini = options.agent === 'agy_cli';
  if (!gemini) {
    const outFlagIndex = args.indexOf('--output-last-message');
    check(outFlagIndex !== -1 && args[outFlagIndex + 1] === placeholder, '缺少 --output-last-message 占位参数');
    args[outFlagIndex + 1] = reportPath;
  }

  let spawnError: string | undefined;
  let exitSignal: NodeJS.Signals | null = null;
  // Native CLI stderr may contain request context; suppress stderr and return bounded structured diagnostics only.
  const child = spawn(cli, args, { cwd: options.cwd, shell: false, stdio: ['ignore', 'pipe', 'ignore'] });
  const exit = new Promise<number | null>((resolve) => {
    child.once('error', (error) => {
      spawnError = error.message;
      resolve(null);
    });
    child.once('close', (code, signal) => {
      exitSignal = signal;
      resolve(code);
    });
  });

  // Drain all stdout events, including after an invalid event. Never print partial model output.
  let session: string | undefined;
  let reportedModel: string | null = null;
  let response: unknown;
  let terminal: 'missing' | 'success' | 'failure' = 'missing';
  const problems = new Set<string>();
  let completed = false;
  const resume = checkOptionalUuid(options.resume);

  for await (const line of createInterface({ input: child.stdout, crlfDelay: Infinity })) {
    if (!line.trim()) continue;
    try {
      const event = JSON.parse(line);
      const tag = gemini ? event.event : event.type;
      if (typeof tag !== 'string' || !tag) problems.add('缺少事件类型');
      if (completed) problems.add('终态后仍有事件');
      if (tag === (gemini ? 'init' : 'thread.started')) {
        const next = gemini ? event.conversation_id : event.thread_id;
        if (
          session ||
          typeof next !== 'string' ||
          !RE_NATIVE_UUID.test(next) ||
          (resume && next.toLowerCase() !== resume.toLowerCase())
        ) {
          problems.add('会话 ID 异常或不匹配');
        } else {
          session = next;
          reportedModel = gemini ? (typeof event.init?.model === 'string' ? event.init.model : null) : null;
          options.onStarted?.({ session, reportedModel });
        }
      }
      if (gemini && tag === 'result') {
        const result = event.result;
        const ok = result?.status === 'SUCCESS';
        const resultConvId = result?.conversation_id;
        const convMismatch =
          resultConvId !== undefined &&
          (typeof resultConvId !== 'string' || !session || resultConvId.toLowerCase() !== session.toLowerCase());
        if (!ok || convMismatch) {
          problems.add('结果状态或会话不符');
        }
        if (!completed) {
          terminal = ok ? 'success' : 'failure';
          response = result?.response;
        } else if (!ok) {
          terminal = 'failure';
        }
        completed = true;
      }
      if (!gemini && tag === 'turn.completed') {
        completed = true;
        if (terminal === 'missing') terminal = 'success';
      }
      if (!gemini && tag === 'turn.failed') terminal = 'failure';
      if (['error', 'turn.failed'].includes(tag)) problems.add(`收到 ${tag} 事件`);
    } catch {
      problems.add('stdout 非法 JSON');
    }
  }

  const code = await exit;
  if (spawnError) problems.add(`启动失败(${spawnError})`);
  if (exitSignal) problems.add(`信号 ${exitSignal}`);
  if (!session) problems.add('缺少会话启动事件');
  if (!completed) problems.add('缺少完成事件');

  let cleanExit = code === 0 && problems.size === 0;
  if (!gemini) {
    if (cleanExit) {
      const readRes = readAndSecureReport(reportPath);
      if (readRes.status === 'unsafe') {
        problems.add('输出报告不是受限普通文件');
        cleanExit = false;
      } else if (readRes.status === 'ok') {
        response = readRes.content;
      }
    } else {
      try {
        const tightened = tightenPrivateRegularFile(reportPath);
        if (!tightened.safe) problems.add('输出报告不是受限普通文件');
      } catch {
        // Best-effort permission tightening on retained failure artifacts; never expose contents.
      }
    }
  }

  if (!cleanExit || typeof response !== 'string' || !response.trim()) {
    const responseType =
      !gemini && !cleanExit
        ? 'unchecked'
        : response === null
          ? 'null'
          : Array.isArray(response)
            ? 'array'
            : typeof response;
    const problemList = [...problems];
    const error = cleanExit
      ? `缺少非空最终报告，核对临时目录 ${reportDir}，保留原会话`
      : `${cli} 未完整成功，退出码 ${code}${problemList.length ? `（${problemList.join('；')}）` : ''}。核对临时目录 ${reportDir}，禁止自动重试或降级`;
    return {
      ok: false,
      error,
      session: session ?? null,
      cliVersion,
      reportDir,
      diagnostic: {
        exitCode: code,
        signal: exitSignal,
        terminal,
        responseType,
        responseBytes: typeof response === 'string' ? Buffer.byteLength(response) : null,
        problems: problemList,
      },
      retry: false,
    };
  }

  if (gemini) writePrivateReport(reportPath, response);
  return {
    ok: true,
    session: session!,
    reportedModel,
    cliVersion,
    reportPath,
    reportDir,
    responseBytes: Buffer.byteLength(response),
  };
}

function readPromptFile(file: string): string {
  const st = statSync(file, { throwIfNoEntry: false });
  check(st?.isFile(), `prompt 文件不存在或不是普通文件：${file}`);
  const buf = readFileSync(file);
  check(buf.length > 0 && !buf.includes(0), 'prompt 文件不能为空且必须为纯文本');
  const content = new TextDecoder('utf-8', { fatal: true }).decode(buf);
  check(content.trim().length > 0, 'prompt 内容不能为空');
  return content;
}

function checkUniqueTokens(tokens: { kind: string; name?: string; value?: string }[]) {
  const seen = new Set<string>();
  for (const token of tokens) {
    if (token.kind !== 'option' || !token.name) continue;
    check(!seen.has(token.name), `重复参数 --${token.name}`);
    seen.add(token.name);
    check(token.value === undefined || token.value.trim().length > 0, `参数不能为空 --${token.name}`);
  }
}

async function runStandaloneCli(argv: string[]) {
  const [action, ...rest] = argv;
  check(
    action === 'send',
    '用法：local_cli_transport.mts send --to <agy_cli|codex_cli> --cwd <dir> --prompt-file <path> [--permission read-only|unrestricted] [--model <m>] [--effort <e>] [--resume <uuid>] [--non-git]'
  );
  const str = { type: 'string' } as const;
  const flag = { type: 'boolean' } as const;
  const { values: v, tokens } = parseArgs({
    args: rest,
    tokens: true,
    allowPositionals: false,
    options: {
      to: str,
      cwd: str,
      'prompt-file': str,
      permission: str,
      model: str,
      effort: str,
      resume: str,
      'non-git': flag,
    },
  });
  checkUniqueTokens(tokens);
  check(v.to === 'agy_cli' || v.to === 'codex_cli', '需填写 --to agy_cli 或 codex_cli');
  check(v.cwd && v.cwd.trim(), '缺少 --cwd');
  check(v['prompt-file'] && v['prompt-file'].trim(), '缺少 --prompt-file');
  const permission = (v.permission ?? 'read-only') as PermissionProfile;
  check(permission === 'read-only' || permission === 'unrestricted', '需填写 --permission read-only 或 unrestricted');

  const prompt = readPromptFile(v['prompt-file']);
  const result = await runCliCommand({
    agent: v.to,
    cwd: realpathSync(v.cwd),
    prompt,
    permissionProfile: permission,
    model: v.model,
    effort: v.effort,
    resume: v.resume,
    nonGit: !!v['non-git'],
    onStarted: ({ session, reportedModel }) => {
      process.stdout.write(JSON.stringify({ event: 'started', agent: v.to, session, reportedModel }) + '\n');
    },
  });

  if (!result.ok) {
    process.stdout.write(
      JSON.stringify({
        status: 'failed',
        error: result.error,
        cliVersion: result.cliVersion,
        diagnostic: result.diagnostic,
        retry: false,
      }) + '\n'
    );
    process.exitCode = 1;
    return;
  }
  process.stdout.write(
    JSON.stringify({
      event: 'received',
      agent: v.to,
      permission,
      cliVersion: result.cliVersion,
      session: result.session,
      reportedModel: result.reportedModel,
      reportPath: result.reportPath,
      responseBytes: result.responseBytes,
    }) + '\n'
  );
}

const isMain =
  typeof process.argv[1] === 'string' &&
  existsSync(process.argv[1]) &&
  realpathSync(fileURLToPath(import.meta.url)) === realpathSync(process.argv[1]);

if (isMain) {
  runStandaloneCli(process.argv.slice(2)).catch((error: Error) => {
    process.stdout.write(JSON.stringify({ status: 'failed', error: error.message, retry: false }) + '\n');
    process.exitCode = 1;
  });
}
