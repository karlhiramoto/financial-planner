import { type ChildProcess, spawn, spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import net from 'node:net';
import path from 'node:path';
import { StringDecoder } from 'node:string_decoder';
import { test as base, expect } from '@playwright/test';
import { type StrictGuardHandle, attachStrictGuards, resetHarness } from './helpers';

const HOST = '127.0.0.1';
const PORT_BASE = 18765;
const PORT_STRIDE = 10;
const MAX_SPAWN_ATTEMPTS = 3;
const HEALTH_TIMEOUT_MS = 60_000;
const HEALTH_POLL_INTERVAL_MS = 100;
const PIPE_DRAIN_GRACE_MS = 500;
const SHUTDOWN_GRACE_MS = 5_000;
const GROUP_POLL_INTERVAL_MS = 50;
const MAX_LOG_BUFFER_CHARS = 64 * 1024;
const ALLOWED_LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]']);
const BIND_COLLISION_RE =
  /address already in use|eaddrinuse|errno (?:48|98|10048)|winerror 10048|only one usage of each socket address/i;

interface WorkerFixtures {
  harnessUrl: string;
}

interface TestFixtures {
  strictGuards: StrictGuardHandle;
}

function appendBounded(buffer: string, chunk: string): string {
  const combined = buffer + chunk;
  if (combined.length <= MAX_LOG_BUFFER_CHARS) {
    return combined;
  }
  let start = combined.length - MAX_LOG_BUFFER_CHARS;
  const firstCodeUnit = combined.charCodeAt(start);
  if (firstCodeUnit >= 0xdc00 && firstCodeUnit <= 0xdfff) {
    start += 1;
  }
  return combined.slice(start);
}

async function raceWithTimeout<T>(
  promise: Promise<T>,
  ms: number,
  onTimeout: () => T,
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<T>((resolve) => {
        timer = setTimeout(() => resolve(onTimeout()), ms);
      }),
    ]);
  } finally {
    if (timer !== undefined) {
      clearTimeout(timer);
    }
  }
}

function validateExternalHarnessUrl(rawUrl: string): string {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error('FP_HARNESS_URL must be a valid HTTP(S) loopback URL (e.g., http://127.0.0.1:8765).');
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`FP_HARNESS_URL scheme must be http: or https:, got ${parsed.protocol}`);
  }
  if (!ALLOWED_LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) {
    throw new Error(
      `FP_HARNESS_URL must point to a loopback host (127.0.0.1, localhost, or [::1]), got ${parsed.hostname}`,
    );
  }
  const afterScheme = rawUrl.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:[/\\]*/, '');
  const authority = afterScheme.split(/[/?#]/, 1)[0] ?? '';
  if (parsed.username || parsed.password || authority.includes('@')) {
    throw new Error('FP_HARNESS_URL must not contain embedded credentials.');
  }
  if (parsed.search || parsed.hash) {
    throw new Error('FP_HARNESS_URL must not contain query parameters or fragments.');
  }
  const cleanPath = parsed.pathname.replace(/\/+$/, '');
  if (cleanPath !== '') {
    throw new Error('FP_HARNESS_URL must not include a URL path.');
  }
  return parsed.origin;
}

function isPortAvailable(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.unref();
    server.once('error', () => resolve(false));
    server.listen(port, HOST, () => {
      server.close(() => resolve(true));
    });
  });
}

function allocateEphemeralPort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.once('error', reject);
    server.listen(0, HOST, () => {
      const addr = server.address();
      if (!addr || typeof addr === 'string') {
        server.close(() => reject(new Error('Failed to determine OS ephemeral port.')));
        return;
      }
      const { port } = addr;
      server.close((err) => {
        if (err) reject(err);
        else resolve(port);
      });
    });
  });
}

async function pickWorkerPort(parallelIndex: number, attempt: number): Promise<number> {
  if (attempt === 0) {
    const start = PORT_BASE + parallelIndex * PORT_STRIDE;
    for (let offset = 0; offset < PORT_STRIDE; offset += 1) {
      const candidate = start + offset;
      if (candidate <= 65535 && (await isPortAvailable(candidate))) {
        return candidate;
      }
    }
  }
  return allocateEphemeralPort();
}

function isPosixGroupAlive(pgid: number): boolean {
  try {
    process.kill(-pgid, 0);
    return true;
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === 'EPERM';
  }
}

async function waitForPosixGroupExit(pgid: number, timeoutMs: number): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (!isPosixGroupAlive(pgid)) {
      return true;
    }
    await new Promise((resolve) => setTimeout(resolve, GROUP_POLL_INTERVAL_MS));
  }
  return !isPosixGroupAlive(pgid);
}

function signalPosixProcess(child: ChildProcess, signal: NodeJS.Signals): void {
  if (child.pid !== undefined) {
    try {
      // Negative PID signals the detached process group so both `uv` and child `uvicorn` receive the signal.
      process.kill(-child.pid, signal);
      return;
    } catch (err) {
      const code = (err as NodeJS.ErrnoException).code;
      if (code === 'ESRCH') {
        return;
      }
    }
  }
  if (child.exitCode === null && child.signalCode === null) {
    try {
      child.kill(signal);
    } catch {
      // Best-effort signal delivery.
    }
  }
}

function terminateWindowsTree(child: ChildProcess): void {
  if (child.pid === undefined || child.exitCode !== null || child.signalCode !== null) {
    return;
  }
  // Kill the entire process tree so uv.exe never orphans python.exe on Windows.
  // Forceful termination bypasses uvicorn lifespan cleanup, so synthetic fp-demo-harness-* dirs may remain in %TEMP%.
  const killed = spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], {
    stdio: 'ignore',
    timeout: SHUTDOWN_GRACE_MS,
  });
  if (killed.error || killed.status !== 0) {
    try {
      child.kill();
    } catch {
      // Process already exited.
    }
  }
}

async function stopHarnessProcess(
  child: ChildProcess,
  closePromise: Promise<void>,
  removeExitListener: () => void,
): Promise<void> {
  if (child.pid === undefined) {
    removeExitListener();
    return;
  }

  if (process.platform === 'win32') {
    if (child.exitCode !== null || child.signalCode !== null) {
      await raceWithTimeout(closePromise, PIPE_DRAIN_GRACE_MS, () => undefined);
      removeExitListener();
      return;
    }
    terminateWindowsTree(child);
    await raceWithTimeout(closePromise, SHUTDOWN_GRACE_MS, () => undefined);
    if (child.exitCode !== null || child.signalCode !== null) {
      removeExitListener();
    }
    return;
  }

  const pgid = child.pid;
  const directExited = child.exitCode !== null || child.signalCode !== null;
  if (directExited && !isPosixGroupAlive(pgid)) {
    removeExitListener();
    await raceWithTimeout(closePromise, PIPE_DRAIN_GRACE_MS, () => undefined);
    return;
  }

  // Send SIGTERM to the detached process group so uvicorn runs lifespan teardown and removes its temp dir.
  signalPosixProcess(child, 'SIGTERM');

  const groupExitedGracefully = await waitForPosixGroupExit(pgid, SHUTDOWN_GRACE_MS);
  let groupAlive = !groupExitedGracefully;
  if (groupAlive) {
    signalPosixProcess(child, 'SIGKILL');
    groupAlive = !(await waitForPosixGroupExit(pgid, SHUTDOWN_GRACE_MS));
  }
  if (!groupAlive) {
    removeExitListener();
  }
  await raceWithTimeout(closePromise, PIPE_DRAIN_GRACE_MS, () => undefined);
}

async function waitForHealth(
  url: string,
  child: ChildProcess | null,
  closePromise: Promise<void> | null,
  getLogs: () => string,
  getSpawnError: () => Error | null,
  expectedInstanceId: string | null,
  timeoutMs = HEALTH_TIMEOUT_MS,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  const healthUrl = `${url}/api/harness/health`;
  let lastError = 'no response yet';

  while (Date.now() < deadline) {
    const spawnErr = getSpawnError();
    if (spawnErr) {
      throw new Error(`Failed to spawn harness process for ${healthUrl}: ${spawnErr.message}`);
    }
    if (child && (child.exitCode !== null || child.signalCode !== null)) {
      if (closePromise) {
        // Wait briefly for stderr/stdout pipes to flush before inspecting logs or retrying bind collisions.
        await raceWithTimeout(closePromise, PIPE_DRAIN_GRACE_MS, () => undefined);
      }
      const exitReason =
        child.exitCode !== null ? `code ${child.exitCode}` : `signal ${child.signalCode}`;
      throw new Error(
        `Harness process exited early with ${exitReason} before becoming healthy at ${healthUrl}.\n` +
          `Captured output:\n${getLogs() || '(no output)'}`,
      );
    }

    try {
      const pollTimeoutMs = Math.max(1, Math.min(5_000, deadline - Date.now()));
      const res = await fetch(healthUrl, { signal: AbortSignal.timeout(pollTimeoutMs) });
      if (res.ok) {
        const body = (await res.json()) as Record<string, unknown>;
        const modeOk =
          expectedInstanceId !== null
            ? body?.data_mode === 'demo'
            : body?.data_mode === 'demo' || body?.data_mode === 'live';
        const instanceOk =
          expectedInstanceId === null || body?.instance_id === expectedInstanceId;
        if (body?.status === 'ok' && modeOk && instanceOk) {
          return;
        }
        lastError =
          expectedInstanceId !== null
            ? 'unexpected health payload (expected matching demo instance)'
            : 'unexpected health payload';
      } else {
        lastError = `HTTP ${res.status}`;
      }
    } catch (err) {
      lastError = err instanceof Error ? err.message : String(err);
    }

    const sleepMs = Math.min(HEALTH_POLL_INTERVAL_MS, deadline - Date.now());
    if (sleepMs > 0) {
      await new Promise((resolve) => setTimeout(resolve, sleepMs));
    }
  }

  throw new Error(
    `Timed out waiting for harness health check at ${healthUrl} after ${timeoutMs}ms (${lastError}).\n` +
      `Captured output:\n${getLogs() || '(no output)'}`,
  );
}

export const test = base.extend<TestFixtures, WorkerFixtures>({
  harnessUrl: [
    async ({}, use, workerInfo) => {
      const externalUrl = process.env.FP_HARNESS_URL?.trim();
      if (externalUrl) {
        if (workerInfo.config.workers > 1) {
          throw new Error(
            'FP_HARNESS_URL requires --workers=1 (a single shared harness cannot isolate parallel workers).',
          );
        }
        const normalized = validateExternalHarnessUrl(externalUrl);
        await waitForHealth(normalized, null, null, () => '', () => null, null);
        await use(normalized);
        return;
      }

      const repoRoot = path.resolve(import.meta.dirname, '..', '..');
      const serverDir = path.join(repoRoot, 'server');
      const isPosix = process.platform !== 'win32';
      const startupDeadline = Date.now() + HEALTH_TIMEOUT_MS;

      let lastErr: unknown;
      for (let attempt = 0; attempt < MAX_SPAWN_ATTEMPTS; attempt += 1) {
        if (attempt > 0 && startupDeadline - Date.now() < HEALTH_POLL_INTERVAL_MS) {
          break;
        }
        const port = await pickWorkerPort(workerInfo.parallelIndex, attempt);
        if (attempt > 0 && startupDeadline - Date.now() < HEALTH_POLL_INTERVAL_MS) {
          break;
        }
        const instanceId = randomUUID();
        const url = `http://${HOST}:${port}`;
        const stdoutDecoder = new StringDecoder('utf8');
        const stderrDecoder = new StringDecoder('utf8');
        let logs = '';
        let spawnError: Error | null = null;

        const child = spawn(
          'uv',
          [
            'run',
            '--no-sync',
            '--directory',
            serverDir,
            'financial-planner-harness',
            '--host',
            HOST,
            '--port',
            String(port),
            '--no-open',
          ],
          {
            cwd: repoRoot,
            detached: isPosix,
            env: {
              ...process.env,
              UV_NO_SYNC: '1',
              PYTHONUTF8: '1',
              FP_HARNESS_INSTANCE_ID: instanceId,
            },
            stdio: ['ignore', 'pipe', 'pipe'],
          },
        );

        // Fixture teardown never runs if the worker exits while waitForHealth is pending
        // (e.g. Ctrl-C / IPC __stop__), so terminate the harness tree synchronously on exit.
        const killOnExit = () => {
          if (isPosix) {
            signalPosixProcess(child, 'SIGTERM');
          } else {
            terminateWindowsTree(child);
          }
        };
        const removeExitListener = () => process.removeListener('exit', killOnExit);
        process.once('exit', killOnExit);

        const closePromise = new Promise<void>((resolve) => {
          child.once('close', () => {
            if (!isPosix || child.pid === undefined || !isPosixGroupAlive(child.pid)) {
              removeExitListener();
            }
            logs = appendBounded(logs, stdoutDecoder.end() + stderrDecoder.end());
            resolve();
          });
        });

        child.stdout?.on('data', (chunk: Buffer) => {
          logs = appendBounded(logs, stdoutDecoder.write(chunk));
        });
        child.stderr?.on('data', (chunk: Buffer) => {
          logs = appendBounded(logs, stderrDecoder.write(chunk));
        });
        child.once('error', (err) => {
          spawnError = err;
          logs = appendBounded(logs, `\n[spawn error] ${err.message}\n`);
        });

        try {
          const remainingMs = Math.max(0, startupDeadline - Date.now());
          await waitForHealth(
            url,
            child,
            closePromise,
            () => logs,
            () => spawnError,
            instanceId,
            remainingMs,
          );
        } catch (err) {
          await stopHarnessProcess(child, closePromise, removeExitListener);
          lastErr = err;
          const isBindCollision =
            !spawnError &&
            attempt + 1 < MAX_SPAWN_ATTEMPTS &&
            Date.now() < startupDeadline &&
            BIND_COLLISION_RE.test(logs);
          if (isBindCollision) {
            continue;
          }
          throw err;
        }

        try {
          await use(url);
        } finally {
          await stopHarnessProcess(child, closePromise, removeExitListener);
        }
        return;
      }

      throw lastErr instanceof Error ? lastErr : new Error('Failed to start isolated harness server.');
    },
    // Cover the shared HEALTH_TIMEOUT_MS startup window plus worst-case per-attempt teardown/drain grace.
    {
      scope: 'worker',
      timeout: HEALTH_TIMEOUT_MS + MAX_SPAWN_ATTEMPTS * (2 * SHUTDOWN_GRACE_MS + PIPE_DRAIN_GRACE_MS) + 15_000,
    },
  ],

  baseURL: async ({ harnessUrl }, use) => {
    await use(harnessUrl);
  },

  strictGuards: [
    async ({ page, request }, use) => {
      await resetHarness(request, { mode: 'demo', seed_extras: false, ip_country: 'US' });
      const guards = await attachStrictGuards(page);
      await use(guards);
      guards.assertClean();
    },
    { auto: true },
  ],
});

export { expect };
