import { spawnSync } from 'node:child_process';
import path from 'node:path';

const UV_SYNC_TIMEOUT_MS = 120_000;

/**
 * Runs once before Playwright spawns parallel workers so `server/.venv` is synced
 * upfront and every worker can launch its harness with `uv run --no-sync` without
 * racing on the lockfile or Windows `.exe` launchers.
 */
export default function globalSetup(): void {
  if (process.env.FP_HARNESS_URL?.trim() || process.env.UV_NO_SYNC === '1') {
    return;
  }

  const repoRoot = path.resolve(import.meta.dirname, '..', '..');
  const serverDir = path.join(repoRoot, 'server');
  const result = spawnSync('uv', ['sync', '--frozen', '--extra', 'dev', '--directory', serverDir], {
    cwd: repoRoot,
    stdio: 'inherit',
    timeout: UV_SYNC_TIMEOUT_MS,
  });

  if (result.error) {
    const code = (result.error as NodeJS.ErrnoException).code;
    if (code === 'ETIMEDOUT') {
      throw new Error(`'uv sync --frozen --extra dev' timed out after ${UV_SYNC_TIMEOUT_MS}ms in globalSetup.`);
    }
    throw new Error(`Failed to execute 'uv sync' in globalSetup: ${result.error.message}`);
  }
  if (result.signal) {
    throw new Error(`'uv sync --frozen --extra dev' terminated by signal ${result.signal}.`);
  }
  if (result.status !== 0) {
    throw new Error(`'uv sync --frozen --extra dev' failed with exit code ${result.status ?? 'unknown'}.`);
  }
}
