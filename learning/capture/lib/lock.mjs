/**
 * lock.mjs — atomic file locking + JSONL append via Python fcntl.flock subprocess.
 *
 * macOS does not ship `flock(1)` and BSD `lockf(1)` has different semantics. We
 * spawn a small Python helper that acquires `fcntl.flock(fd, LOCK_EX)` on a
 * dedicated lock file, signals "LOCKED" on stdout, then waits for stdin EOF
 * before releasing. This gives us POSIX advisory locking semantics that work
 * across processes/agents without any non-stdlib dependency.
 *
 * Public API:
 *   - withFileLock(lockPath, fn): acquire lock, await fn(), release.
 *   - appendJsonlAtomic(filePath, lockPath, entry): lock + append + fsync.
 *   - LockTimeoutError: thrown on 30s acquire timeout.
 */

import { spawn } from 'node:child_process';
import { open } from 'node:fs/promises';

const ACQUIRE_TIMEOUT_MS = 30_000;

export class LockTimeoutError extends Error {
  constructor(lockPath, timeoutMs) {
    super(`failed to acquire lock ${lockPath} within ${timeoutMs}ms`);
    this.name = 'LockTimeoutError';
    this.lockPath = lockPath;
    this.timeoutMs = timeoutMs;
  }
}

const PY_LOCK_HELPER = `
import fcntl
import os
import sys

lock_path = sys.argv[1]
fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    sys.stdout.write("LOCKED\\n")
    sys.stdout.flush()
    sys.stdin.read()
finally:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    os.close(fd)
`;

/**
 * Acquire an exclusive POSIX advisory lock on lockPath, run fn(), release.
 * @template T
 * @param {string} lockPath absolute path to lock sentinel file
 * @param {() => Promise<T> | T} fn body run while holding lock
 * @returns {Promise<T>}
 */
export async function withFileLock(lockPath, fn) {
  const child = spawn('python3', ['-c', PY_LOCK_HELPER, lockPath], {
    stdio: ['pipe', 'pipe', 'pipe'],
  });

  let acquired = false;
  let stderrBuf = '';

  child.stderr.on('data', (chunk) => {
    stderrBuf += chunk.toString('utf8');
  });

  const lockReady = new Promise((resolve, reject) => {
    let stdoutBuf = '';
    const onData = (chunk) => {
      stdoutBuf += chunk.toString('utf8');
      if (stdoutBuf.includes('LOCKED')) {
        acquired = true;
        child.stdout.off('data', onData);
        resolve();
      }
    };
    child.stdout.on('data', onData);

    child.once('error', (err) => reject(err));
    child.once('exit', (code, signal) => {
      if (!acquired) {
        reject(new Error(
          `lock helper exited before acquiring: code=${code} signal=${signal} stderr=${stderrBuf.trim()}`,
        ));
      }
    });
  });

  const timeoutPromise = new Promise((_, reject) => {
    const t = setTimeout(() => {
      reject(new LockTimeoutError(lockPath, ACQUIRE_TIMEOUT_MS));
    }, ACQUIRE_TIMEOUT_MS);
    lockReady.then(() => clearTimeout(t), () => clearTimeout(t));
  });

  try {
    await Promise.race([lockReady, timeoutPromise]);
  } catch (err) {
    try { child.kill('SIGKILL'); } catch { /* ignore */ }
    throw err;
  }

  let result;
  try {
    result = await fn();
  } finally {
    try { child.stdin.end(); } catch { /* ignore */ }
    await new Promise((resolve) => {
      if (child.exitCode !== null || child.signalCode !== null) {
        resolve();
        return;
      }
      child.once('exit', () => resolve());
      setTimeout(() => {
        try { child.kill('SIGKILL'); } catch { /* ignore */ }
        resolve();
      }, 5_000).unref();
    });
  }

  return result;
}

/**
 * Append a single JSON entry as a line to filePath under lock.
 * Performs fsync after write to flush dirty pages.
 * Caller is responsible for read-modify-write logic; this fn only writes.
 *
 * @param {string} filePath JSONL target
 * @param {string} lockPath lock sentinel
 * @param {Record<string, unknown>} entry JSON-serializable object
 * @returns {Promise<void>}
 */
export async function appendJsonlAtomic(filePath, lockPath, entry) {
  if (entry === null || typeof entry !== 'object') {
    throw new TypeError('appendJsonlAtomic: entry must be an object');
  }
  const line = JSON.stringify(entry) + '\n';
  await withFileLock(lockPath, async () => {
    const fh = await open(filePath, 'a');
    try {
      await fh.appendFile(line, { encoding: 'utf8' });
      await fh.sync();
    } finally {
      await fh.close();
    }
  });
}
