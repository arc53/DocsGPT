import type { TFunction } from 'i18next';

import { abbreviateCount } from '../components/chunkUtils';
import type { Doc } from '../models/misc';
import { formatCount } from '../utils/dateTimeUtils';

/**
 * A partly indexed source (sources API, `ingest_limit`): the files that fit
 * under its token limit are indexed, the rest are left out until they
 * change, files are removed or the limit goes up.
 */
export type SourceIngestLimit = {
  state: 'partial';
  indexed_files: number;
  total_files: number;
  skipped_files: number;
  indexed_tokens: number;
  limit: number;
  at?: string | null;
};

/**
 * Files of a source waiting for OCR (sources API, `ocr_skipped`): OCR was
 * not run for them because the usage quota is used up (`budget`), nobody
 * can be billed for it (`no_payer`), or OCR is turned off for the source
 * (`off`). The rest of the source is indexed.
 */
export type SourceOcrSkipped = {
  reason: 'budget' | 'no_payer' | 'off' | string;
  files: number;
  since?: string | null;
};

/** One line about a source that is indexed, but not whole. */
export type SourceStatus = {
  kind: 'partial' | 'ocrSkipped';
  text: string;
  /** What to do about it, for a tooltip. */
  hint?: string;
};

const STATUS = 'settings.sources.status';
const noEscape = { interpolation: { escapeValue: false } };

/**
 * The one status line of a source that syncs but is not indexed whole, worst
 * first: partly indexed ("Partial: 3,120 of 4,048 files, limit 20M tokens"),
 * else OCR skipped ("OCR skipped on 214 files: your usage quota is used
 * up"). A paused sync is worse than both and has its own line
 * (`sourceSyncPausedText`), which the caller shows instead.
 *
 * @param t The translate function.
 * @param doc The source, with the server's `ingest_limit` and `ocr_skipped`.
 * @returns The line, or null for a source with neither state.
 */
export function sourceStatusLine(
  t: TFunction,
  doc: Pick<Doc, 'ingest_limit' | 'ocr_skipped'> | null | undefined,
): SourceStatus | null {
  const partial = doc?.ingest_limit;
  if (partial && partial.state === 'partial') {
    return {
      kind: 'partial',
      text: t(`${STATUS}.partial`, {
        indexed: formatCount(partial.indexed_files),
        total: formatCount(partial.total_files),
        limit: abbreviateCount(partial.limit),
        ...noEscape,
      }),
      hint: t(`${STATUS}.partialHint`),
    };
  }
  const skipped = doc?.ocr_skipped;
  if (skipped && skipped.files > 0) {
    const key =
      skipped.reason === 'no_payer'
        ? 'ocrSkippedNoPayer'
        : skipped.reason === 'off'
          ? 'ocrSkippedOff'
          : 'ocrSkippedBudget';
    return {
      kind: 'ocrSkipped',
      text: t(`${STATUS}.${key}`, {
        count: skipped.files,
        files: formatCount(skipped.files),
        ...noEscape,
      }),
      hint: t(`${STATUS}.${key}Hint`),
    };
  }
  return null;
}

export function sourceWarning(t: TFunction, status: SourceStatus) {
  return {
    level: 'warning' as const,
    label: t(
      status.kind === 'partial'
        ? 'settings.sources.status.partlyIndexed'
        : 'settings.sources.status.ocrSkipped',
    ),
    hint: [status.text, status.hint].filter(Boolean).join(' '),
  };
}
