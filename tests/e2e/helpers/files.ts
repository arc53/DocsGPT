/**
 * Files in a chat, stored by the backend's own code (scripts/e2e/store_files.py).
 */

import { spawnSync } from 'node:child_process';
import { rmSync } from 'node:fs';
import path from 'node:path';

const REPO_ROOT = path.resolve(import.meta.dirname, '../../..');

/**
 * Stores files in a new chat of `sub`, as a tool of the chat does, and returns
 * the chat's id. A name that comes again is the next version of that file.
 */
export function storeFiles(
  sub: string,
  files: { name: string; data: Buffer }[],
  { separateTurns = false } = {},
): string {
  const python =
    process.env.E2E_PYTHON ?? path.join(REPO_ROOT, '.venv', 'bin', 'python');
  const { status, stdout, stderr, error } = spawnSync(
    python,
    [path.join(REPO_ROOT, 'scripts', 'e2e', 'store_files.py')],
    {
      input: JSON.stringify({
        user_id: sub,
        separate_turns: separateTurns,
        files: files.map(({ name, data }) => ({
          name,
          data: data.toString('base64'),
        })),
      }),
      encoding: 'utf8',
      env: {
        POSTGRES_URI: 'postgresql://docsgpt:docsgpt@127.0.0.1:5432/docsgpt_e2e',
        STORAGE_TYPE: 'local',
        ...process.env,
        PYTHONPATH: REPO_ROOT,
      },
    },
  );
  if (status !== 0)
    throw new Error(`store_files.py failed: ${error?.message ?? stderr}`);
  return stdout.trim();
}

/** Takes the files of `sub` out of the storage: their rows go with the next reset. */
export function removeFiles(sub: string): void {
  rmSync(path.join(REPO_ROOT, 'inputs', sub), { recursive: true, force: true });
}
