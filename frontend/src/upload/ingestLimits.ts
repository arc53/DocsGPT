import i18next, { type TFunction } from 'i18next';

import { abbreviateCount } from '../components/chunkUtils';
import { formatCount, intlLocale } from '../utils/dateTimeUtils';

const PROGRESS = 'modals.uploadDoc.progress';

const asNumber = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const BYTE_UNITS = ['byte', 'kilobyte', 'megabyte', 'gigabyte', 'terabyte'];

/**
 * A size in decimal units (1 GB is 1,000 MB), as the server's own message
 * and the storage services word it: "7.6 GB", "200 kB".
 *
 * @param bytes The size in bytes.
 * @param language An app language code; defaults to the current one.
 * @returns The formatted size.
 */
export function decimalBytes(
  bytes: number,
  language: string = i18next.language,
): string {
  let value = Math.max(0, bytes);
  let unit = 0;
  while (value >= 1000 && unit < BYTE_UNITS.length - 1) {
    value /= 1000;
    unit += 1;
  }
  const digits = (shown: number, at: number) =>
    at === 0 || shown >= 100 ? 0 : 1;
  // The unit is picked on the number as shown: 999,960 bytes round to
  // 1,000 kB, which reads "1 MB".
  if (
    unit < BYTE_UNITS.length - 1 &&
    Number(value.toFixed(digits(value, unit))) >= 1000
  ) {
    value /= 1000;
    unit += 1;
  }
  return new Intl.NumberFormat(intlLocale(language), {
    style: 'unit',
    unit: BYTE_UNITS[unit],
    unitDisplay: 'short',
    maximumFractionDigits: digits(value, unit),
  }).format(value);
}

/**
 * A source over a size cap, said in the UI language: the server's own
 * sentence is English. The cap is named by `reason` (a `source.ingest.failed`
 * event) or by `code` (a refused request), with its `limit`:
 *
 * - `too_many_files`, `too_many_tokens`: counted, the limit alone is shown.
 * - `too_big_estimated`: refused from the listing before any download, with
 *   the `estimate` (`tokens`, `files`, `bytes`) that shows why.
 * - `nothing_fits`: every file is over the limit on its own; `file` is the
 *   first of them. With `ocr`, every file but those OCR could not run on.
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
  if (named.includes('nothing_fits') && typeof body.ocr === 'string')
    return t(`${PROGRESS}.nothingFitsOcr`, { limit: abbreviateCount(limit) });
  if (named.includes('nothing_fits'))
    return typeof body.file === 'string' && body.file
      ? t(`${PROGRESS}.nothingFits`, {
          file: body.file,
          limit: abbreviateCount(limit),
          interpolation: { escapeValue: false },
        })
      : null;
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
    size: decimalBytes(asNumber(estimate.bytes) ?? 0),
    interpolation: { escapeValue: false },
  });
}
