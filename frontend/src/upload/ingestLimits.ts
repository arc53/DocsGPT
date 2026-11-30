import type { TFunction } from 'i18next';

import { formatBytes } from '../components/artifactViewUtils';
import { abbreviateCount } from '../components/chunkUtils';
import { formatCount } from '../utils/dateTimeUtils';

const PROGRESS = 'modals.uploadDoc.progress';

const asNumber = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

/**
 * A source over a size cap, said in the UI language: the server's own
 * sentence is English. The cap is named by `reason` (a `source.ingest.failed`
 * event) or by `code` (a refused request), with its `limit`:
 *
 * - `too_many_files`, `too_many_tokens`: counted, the limit alone is shown.
 * - `too_big_estimated`: refused from the listing before any download, with
 *   the `estimate` (`tokens`, `files`, `bytes`) that shows why.
 *
 * @param t The translate function.
 * @param data The event's payload or the response's JSON.
 * @returns The message, or null when `data` names no size cap (or lacks the
 *   numbers), so the caller's other wording applies.
 */
export function ingestLimitMessage(t: TFunction, data: unknown): string | null {
  if (!data || typeof data !== 'object') return null;
  const body = data as Record<string, unknown>;
  const limit = asNumber(body.limit);
  if (limit === null) return null;
  const named = [body.reason, body.code];
  if (named.includes('too_many_files'))
    return t(`${PROGRESS}.tooManyFiles`, { limit: formatCount(limit) });
  if (named.includes('too_many_tokens'))
    return t(`${PROGRESS}.tooManyTokens`, { limit: formatCount(limit) });
  if (!named.includes('too_big_estimated')) return null;
  const estimate =
    body.estimate && typeof body.estimate === 'object'
      ? (body.estimate as Record<string, unknown>)
      : {};
  const tokens = asNumber(estimate.tokens);
  if (tokens === null) return null;
  return t(`${PROGRESS}.tooBigEstimated`, {
    tokens: abbreviateCount(tokens),
    limit: abbreviateCount(limit),
    files: formatCount(asNumber(estimate.files) ?? 0),
    size: formatBytes(asNumber(estimate.bytes) ?? 0),
    interpolation: { escapeValue: false },
  });
}
