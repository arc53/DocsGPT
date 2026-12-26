import type { TFunction } from 'i18next';

import { abbreviateCount } from '../components/chunkUtils';
import type { Doc } from '../models/misc';
import { formatCount } from '../utils/dateTimeUtils';
import { ocrLanguageMessage } from '../utils/ocrLanguageWarning';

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

export type SourceS3Skipped = { files: number; retained: number };

/** One line about a source that is indexed, but not whole. */
export type SourceStatus = {
  kind: 'partial' | 'ocrSkipped' | 's3Skipped' | 'ocrLanguages';
  text: string;
  /** What to do about it, for a tooltip. */
  hint?: string;
};

const STATUS = 'settings.sources.status';
const noEscape = { interpolation: { escapeValue: false } };

/** A policy exclusion may leave an older revision searchable. */
export function s3SkippedStatus(
  t: TFunction,
  summary: SourceS3Skipped,
): SourceStatus {
  return {
    kind: 's3Skipped',
    text: t('settings.sources.s3Skipped.summary', {
      count: summary.files,
      files: formatCount(summary.files),
      ...noEscape,
    }),
    hint: summary.retained
      ? t('settings.sources.s3Skipped.searchable')
      : undefined,
  };
}

/**
 * The most urgent indexing warning for the source card and picker.
 * An open source also lists S3 exclusions and missing OCR languages alongside any other warning.
 *
 * @param t The translate function.
 * @param doc The source with its indexing and download status.
 * @returns The line, or null when there is no warning.
 */
export function sourceStatusLine(
  t: TFunction,
  doc:
    | Pick<
        Doc,
        'ingest_limit' | 'ocr_skipped' | 'ocr_language_warning' | 's3_skipped'
      >
    | null
    | undefined,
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
  if (doc?.ocr_language_warning) {
    return {
      kind: 'ocrLanguages',
      text: ocrLanguageMessage(t, doc.ocr_language_warning, 'source'),
    };
  }
  return doc?.s3_skipped?.files ? s3SkippedStatus(t, doc.s3_skipped) : null;
}

export function sourceWarning(t: TFunction, status: SourceStatus) {
  const labels = {
    partial: 'settings.sources.status.partlyIndexed',
    ocrSkipped: 'settings.sources.status.ocrSkipped',
    s3Skipped: 'settings.sources.s3Skipped.label',
    ocrLanguages: 'ocrLanguageWarning.label',
  };
  return {
    level: 'warning' as const,
    label: t(labels[status.kind]),
    hint: [status.text, status.hint].filter(Boolean).join(' '),
  };
}
