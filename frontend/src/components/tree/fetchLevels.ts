/**
 * The file tree's fetch states (D1), as status levels (DESIGN.md › Status
 * marks): a file the last five or more syncs could not fetch is `warning`
 * ("Couldn't fetch"); one that failed one to four times is `info`
 * ("Retrying"). A folder carries its worst file's. Pure, so the rules are
 * unit-testable.
 */

import type { FetchFailure } from './types';

/** A failing file's level: `warning` once stale, `info` before. */
export type FetchLevel = 'warning' | 'info';

/** How many files under a folder (at any depth) are failing, by level. */
export interface FolderFetchCounts {
  /** Stale: five or more syncs in a row. */
  failing: number;
  /** One to four syncs in a row. */
  retrying: number;
}

/**
 * The level of a file's fetch state.
 *
 * @param failure The file's `fetch_failures` entry.
 * @returns `warning` when stale, `info` after one to four failures, else null.
 */
export function fetchLevel(failure?: FetchFailure | null): FetchLevel | null {
  if (!failure) return null;
  if (failure.stale) return 'warning';
  return (Number(failure.failures) || 0) > 0 ? 'info' : null;
}

/**
 * The failing files under each folder, counted for every ancestor of each
 * failing path. A path the tree no longer holds is not counted.
 *
 * @param failures `fetch_failures`, by file path.
 * @param filePaths The tree's file paths; null counts every path.
 * @returns Counts by folder path ('a', 'a/b').
 */
export function folderFetchCounts(
  failures: Record<string, FetchFailure>,
  filePaths: ReadonlySet<string> | null,
): Map<string, FolderFetchCounts> {
  const counts = new Map<string, FolderFetchCounts>();
  for (const [path, failure] of Object.entries(failures)) {
    const level = fetchLevel(failure);
    if (!level || (filePaths && !filePaths.has(path))) continue;
    const parts = path.split('/');
    for (let depth = 1; depth < parts.length; depth += 1) {
      const folder = parts.slice(0, depth).join('/');
      const entry = counts.get(folder) ?? { failing: 0, retrying: 0 };
      if (level === 'warning') entry.failing += 1;
      else entry.retrying += 1;
      counts.set(folder, entry);
    }
  }
  return counts;
}

/**
 * A folder's level: its worst file's.
 *
 * @param counts The folder's counts.
 * @returns `warning` when a file under it is stale, `info` when one is retrying, else null.
 */
export function folderFetchLevel(
  counts?: FolderFetchCounts | null,
): FetchLevel | null {
  if (!counts) return null;
  if (counts.failing > 0) return 'warning';
  return counts.retrying > 0 ? 'info' : null;
}
