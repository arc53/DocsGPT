import type { TFunction } from 'i18next';
import type { OcrLanguageWarning } from '../../utils/ocrLanguageWarning';

import type { FetchFailure } from './types';

/**
 * A parse warning as `GET /api/sources/<id>/documents` returns it: a stable
 * code (null for text the server can't name), the stored English text, and
 * the number the text carries.
 */
export interface ParseWarning {
  code: string | null;
  message: string;
  count?: number;
}

/** What read a document's text (`source_documents.parse`, allowlisted). */
export interface DocumentParse {
  engine?: string;
  engine_version?: string;
  parsed_at?: string;
  duration_ms?: number;
  cached?: boolean;
  pages?: number;
  partial?: boolean;
  ocr?: {
    pages?: number;
    pages_failed?: number;
    pages_refused?: number;
    language_warning?: OcrLanguageWarning;
  };
  transcript?: { language?: string; duration_s?: number };
  warnings?: ParseWarning[];
}

/**
 * One document's catalog row (`GET /api/sources/<id>/documents?path=`). Every
 * field can be missing: each origin fills what it knows.
 */
export interface SourceDocumentRecord {
  id?: string | null;
  title?: string | null;
  filename?: string | null;
  path?: string | null;
  url?: string | null;
  media_type?: string | null;
  upstream_id?: string | null;
  version?: string | null;
  origin_created_at?: string | null;
  origin_modified_at?: string | null;
  author?: string | null;
  fetched_at?: string | null;
  indexed_at?: string | null;
  parse?: DocumentParse | null;
}

/**
 * The route's answer: the row (null for a document indexed before the catalog,
 * or when the lookup failed: `unavailable`) and its failed fetches.
 */
export interface SourceDocumentResponse {
  document: SourceDocumentRecord | null;
  /** The lookup failed: `document` is null, but the file may have details. */
  unavailable?: boolean;
  /**
   * Several documents have this path (two files of one name in one folder)
   * and no document id picked one: `document` is the first of them.
   */
  shared_path?: boolean;
  fetch_failure: FetchFailure | null;
}

/** The warning codes the panel words itself; any other code shows its stored text. */
const WARNING_KEYS: Record<string, string> = {
  pdf_fonts_without_tounicode:
    'settings.sources.documentDetails.warnings.fontsWithoutUnicode',
  pdf_no_fonts: 'settings.sources.documentDetails.warnings.noFonts',
  pdf_cjk_text_missing:
    'settings.sources.documentDetails.warnings.cjkTextMissing',
};

/**
 * A parse warning in the reader's language, by its code; a warning with no
 * code (or one this build doesn't know) keeps the text it was stored with.
 */
export function warningText(t: TFunction, warning: ParseWarning): string {
  const key = warning.code ? WARNING_KEYS[warning.code] : undefined;
  if (!key) return warning.message;
  return t(key, { count: warning.count ?? 0 });
}

// Format names, not words: the same in every language.
const MEDIA_TYPES: Record<string, string> = {
  'application/pdf': 'PDF',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document':
    'DOCX',
  'application/msword': 'DOC',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'XLSX',
  'application/vnd.ms-excel': 'XLS',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation':
    'PPTX',
  'application/vnd.ms-powerpoint': 'PPT',
  'application/epub+zip': 'EPUB',
  'application/json': 'JSON',
  'application/rtf': 'RTF',
  'text/plain': 'TXT',
  'text/markdown': 'Markdown',
  'text/x-markdown': 'Markdown',
  'text/html': 'HTML',
  'text/csv': 'CSV',
  'text/x-rst': 'reStructuredText',
  'application/vnd.google-apps.document': 'Google Docs',
  'application/vnd.google-apps.spreadsheet': 'Google Sheets',
  'application/vnd.google-apps.presentation': 'Google Slides',
};

/**
 * A file's type as a reader names it ("PDF", "Google Docs"): a known media
 * type's name, else a bare extension in capitals, else the media type as
 * stored. Empty input gives null.
 */
export function mediaTypeLabel(value?: string | null): string | null {
  const raw = (value ?? '').trim();
  if (!raw) return null;
  const mime = raw.toLowerCase().split(';')[0].trim();
  if (MEDIA_TYPES[mime]) return MEDIA_TYPES[mime];
  if (!mime.includes('/')) return mime.replace(/^\./, '').toUpperCase();
  if (mime.startsWith('image/')) return mime.slice(6).toUpperCase();
  return raw;
}

/**
 * The document's type line: its own media type, and the format of the copy
 * that was indexed when that differs (a Google Doc exported as DOCX). The
 * tree's `type` is the indexed copy's.
 */
export function documentTypeLabel(
  t: TFunction,
  mediaType?: string | null,
  treeType?: string | null,
): string | null {
  const original = mediaTypeLabel(mediaType);
  const indexed = mediaTypeLabel(treeType);
  if (original && indexed && original !== indexed) {
    return t('settings.sources.documentDetails.exportedAs', {
      type: original,
      format: indexed,
      interpolation: { escapeValue: false },
    });
  }
  return original ?? indexed;
}

/**
 * The upstream version worth showing: a commit sha shortened, an ETag
 * without its quotes. None when it is only the modified time again (Google
 * Drive's version is its modifiedTime).
 */
export function versionLabel(
  version?: string | null,
  modifiedAt?: string | null,
): string | null {
  const value = (version ?? '').trim();
  if (!value) return null;
  const asDate = Date.parse(value);
  if (/\d{4}-\d{2}-\d{2}/.test(value) && !Number.isNaN(asDate)) {
    const modified = modifiedAt ? Date.parse(modifiedAt) : NaN;
    // A date-shaped version says nothing the dates don't.
    if (Number.isNaN(modified) || Math.abs(asDate - modified) < 1000)
      return null;
  }
  if (/^[0-9a-f]{40}$/i.test(value)) return value.slice(0, 7);
  return value.replace(/^W\//, '').replace(/^"(.*)"$/, '$1');
}

/** A parse's duration as seconds, one decimal under a minute ("4.2 s"). */
export function parseSeconds(durationMs?: number | null): number | null {
  if (durationMs == null || !Number.isFinite(durationMs) || durationMs < 0)
    return null;
  const seconds = durationMs / 1000;
  return seconds < 60 ? Math.round(seconds * 10) / 10 : Math.round(seconds);
}

/**
 * Where a document came from, as its origin section is titled: "In Google
 * Drive" for a synced source's provider, "On the web" for a web page, and
 * "From the file" for an upload, whose author and dates are the file's own
 * properties.
 */
export function originTitle(
  t: TFunction,
  { provider, web }: { provider?: string | null; web?: boolean },
): string {
  if (web) return t('settings.sources.documentDetails.originWeb');
  if (provider)
    return t('settings.sources.documentDetails.originIn', {
      provider,
      interpolation: { escapeValue: false },
    });
  return t('settings.sources.documentDetails.originFile');
}
