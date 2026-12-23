import type { TFunction } from 'i18next';
import { intlLocale } from './dateTimeUtils';

/** Tesseract diagnostics shared by source listings, file details and chat. */
export type OcrLanguageWarning = {
  unavailable?: string[];
  unverified?: string[];
  /** Relative paths for a source or an archive. Single-file reads use the displayed name. */
  files?: string[];
};

function strings(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter(
        (item): item is string => typeof item === 'string' && !!item.trim(),
      )
    : [];
}

/** Keep only structured fields from an upload event or a polled task result. */
export function readOcrLanguageWarning(
  value: unknown,
): OcrLanguageWarning | undefined {
  if (!value || typeof value !== 'object') return undefined;
  const raw = value as Record<string, unknown>;
  const unavailable = strings(raw.unavailable);
  const unverified = strings(raw.unverified);
  if (!unavailable.length && !unverified.length) return undefined;
  const files = strings(raw.files);
  return {
    ...(unavailable.length ? { unavailable } : {}),
    ...(unverified.length ? { unverified } : {}),
    ...(files.length ? { files } : {}),
  };
}

/** Name the affected files, distinguish load errors from failed checks and explain how to retry. */
export function ocrLanguageMessage(
  t: TFunction,
  warning: OcrLanguageWarning,
  kind: 'source' | 'attachment' | 'originalKept' | 'failed',
  fileName = '',
): string {
  const format = new Intl.ListFormat(intlLocale(), { type: 'conjunction' });
  const files = warning.files?.length ? format.format(warning.files) : fileName;
  // React already escapes filenames, so an ampersand should render literally.
  const interpolation = { escapeValue: false };
  const introduction =
    kind === 'originalKept'
      ? 'ocrLanguageWarning.originalKept'
      : kind === 'failed'
        ? 'ocrLanguageWarning.failed'
        : 'ocrLanguageWarning.incomplete';
  const retry =
    kind === 'source'
      ? 'ocrLanguageWarning.retrySource'
      : kind === 'failed'
        ? 'ocrLanguageWarning.retryUpload'
        : 'ocrLanguageWarning.retryAttachment';
  return [
    t(introduction, { files, interpolation }),
    warning.unavailable?.length &&
      t('ocrLanguageWarning.unavailable', {
        languages: format.format(warning.unavailable),
        interpolation,
      }),
    warning.unverified?.length &&
      t('ocrLanguageWarning.unverified', {
        languages: format.format(warning.unverified),
        interpolation,
      }),
    t('ocrLanguageWarning.repair'),
    t(retry),
  ]
    .filter(Boolean)
    .join(' ');
}
