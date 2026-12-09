/**
 * Pure helpers for the chunk cards in the source viewer. Kept free of React so
 * the formatting rules are unit-testable in isolation.
 */

import i18next, { type TFunction } from 'i18next';

import { ChunkType } from '../settings/types';
import { formatCount, intlLocale } from '../utils/dateTimeUtils';

/**
 * A chunk a source view opens as soon as it lists it: a citation opened in
 * Knowledge. `search` (the answer's excerpt, a verbatim prefix of the chunk)
 * puts it on the first page, `id` picks it among the hits, and `path` is its
 * file in a source with a folder structure.
 */
export type LinkedChunk = { id?: string; search: string; path?: string };

/**
 * Whether a refused chunk write was turned away because a page change or a
 * sync holds the source (409 `source_busy`): it can be tried again.
 *
 * @param response The refused response; its body is read.
 */
export async function isSourceBusy(response: Response): Promise<boolean> {
  if (response.status !== 409) return false;
  const data = await response.json().catch(() => null);
  return data?.code === 'source_busy';
}

/**
 * Why a chunk add or edit was refused: `busy` (409 `source_busy`, try again
 * later), `reingest` (409 `embedding_model_mismatch`: the source was indexed
 * with another embedding model, so it has to be re-ingested before its chunks
 * can change) or `failed`.
 *
 * @param response The refused response; its body is read.
 */
export async function chunkSaveError(
  response: Response,
): Promise<'busy' | 'reingest' | 'failed'> {
  if (response.status !== 409) return 'failed';
  const data = await response.json().catch(() => null);
  if (data?.code === 'source_busy') return 'busy';
  if (data?.code === 'embedding_model_mismatch') return 'reingest';
  return 'failed';
}

/** Joins the parts of a chunk's location, and the facts on its meta line. */
const LOCATION_SEPARATOR = ' · ';

/** A value as one trimmed line; '' for anything but a string or a number. */
function cleanText(value: unknown): string {
  if (typeof value !== 'string' && typeof value !== 'number') return '';
  return String(value).split(/\s+/).filter(Boolean).join(' ');
}

/** A value as a finite, non-negative number, or null (a store can hand back "14" or "inf"). */
function locNumber(value: unknown): number | null {
  const number =
    typeof value === 'string' && value.trim() !== ''
      ? Number(value)
      : typeof value === 'number'
        ? value
        : NaN;
  return Number.isFinite(number) && number >= 0 ? number : null;
}

/** "3", "3–5", or null without a start; an end that reads as the start is no range. */
function locSpan(
  start: unknown,
  end: unknown,
  format: (value: number) => string,
): { text: string; range: boolean } | null {
  const first = locNumber(start);
  if (first === null) return null;
  const last = locNumber(end);
  if (last === null || format(last) === format(first))
    return { text: format(first), range: false };
  return { text: `${format(first)}–${format(last)}`, range: true };
}

/** "m:ss", or "h:mm:ss" from an hour on. */
function clock(seconds: number): string {
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = String(total % 60).padStart(2, '0');
  return hours
    ? `${hours}:${String(minutes).padStart(2, '0')}:${secs}`
    : `${minutes}:${secs}`;
}

const whole = (value: number) => String(Math.trunc(value));

/**
 * The parts of a location, in the order `retriever/labels.py` `location_text`
 * words them: pages, headings, a time range, a sheet and its rows, the page
 * and row words in the UI language.
 */
function locationParts(at: Record<string, unknown>, t: TFunction): string[] {
  const parts: string[] = [];
  const pages = locSpan(at.page_start, at.page_end, whole);
  if (pages)
    parts.push(
      t(`settings.sources.chunkLocation.${pages.range ? 'pages' : 'page'}`, {
        value: pages.text,
      }),
    );
  if (Array.isArray(at.heading_path)) {
    const names = at.heading_path.map(cleanText).filter(Boolean);
    if (names.length) parts.push(`§ ${names.join(' › ')}`);
  }
  const times = locSpan(at.t_start, at.t_end, clock);
  if (times) parts.push(times.text);
  const sheet = cleanText(at.sheet);
  if (sheet) parts.push(sheet);
  const rows = locSpan(at.row_start, at.row_end, whole);
  if (rows)
    parts.push(
      t(`settings.sources.chunkLocation.${rows.range ? 'rows' : 'row'}`, {
        value: rows.text,
      }),
    );
  return parts;
}

/** `value` as a plain object, or null. */
function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * Where in its document a chunk sits, from its `loc`: pages, headings, a time
 * range, a sheet and its rows, joined with " · " for the meta line. The parts
 * are the ones the model and the citations read (`retriever/labels.py`
 * `location_of`); the page and row words are the UI language's here, while
 * the model's labels stay English.
 *
 * @param metadata The chunk's metadata.
 * @param t The translate function; a component passes its own, so the words
 *   follow a language change.
 * @returns e.g. "p. 14 · § 7 Liability › 7.2 Limitation", or null.
 */
export function chunkLocation(
  metadata: ChunkType['metadata'],
  t: TFunction = i18next.t,
): string | null {
  const at = asRecord(metadata?.loc);
  if (!at) return null;
  const parts = locationParts(at, t);
  return parts.length ? parts.join(LOCATION_SEPARATOR) : null;
}

/** The parts of a sent `loc` this client can word (`retriever/labels.py` `locator_of`). */
const LOCATOR_KEYS = new Set([
  'key',
  'page_start',
  'page_end',
  'heading_path',
  't_start',
  't_end',
  'sheet',
  'row_start',
  'row_end',
]);

/**
 * Where a retrieved chunk sits, as a citation, the graph view and the
 * retrieval test show it: worded in the UI language from the `loc` the server
 * sends beside `location` (an S3 object's key first, then the parts
 * `chunkLocation` words), joined with ", " as the English `location` is, so in
 * English the two read the same. Without a `loc` (an answer stored before it
 * was sent), or with a part this client cannot word, it is the stored
 * `location`, in English.
 *
 * @param labels The chunk's labels: its `location` and `loc`.
 * @param t The translate function.
 * @returns e.g. "S. 14, § 7 Liability", or null when neither says anything.
 */
export function labelLocation(
  labels: { loc?: unknown; location?: unknown } | null | undefined,
  t: TFunction = i18next.t,
): string | null {
  const stored =
    typeof labels?.location === 'string' ? labels.location.trim() : '';
  const at = asRecord(labels?.loc);
  if (!at || Object.keys(at).some((key) => !LOCATOR_KEYS.has(key)))
    return stored || null;
  const key = typeof at.key === 'string' ? at.key : '';
  const parts = [...(key ? [key] : []), ...locationParts(at, t)];
  return parts.length ? parts.join(', ') : stored || null;
}

/**
 * The keys a chunk's origin date is read from, best first: the document's
 * own, then the dates older loaders stored (`retriever/labels.py` `DATE_KEYS`).
 */
const DATE_KEYS = [
  'origin_modified_at',
  'origin_created_at',
  'last_modified',
  'updated_at',
  'published_at',
  'created_at',
] as const;

/**
 * The document's date answers cite the chunk with: modified, else created,
 * else an older loader's date, as its UTC day (the model's `date`).
 *
 * @param metadata The chunk's metadata.
 * @returns "YYYY-MM-DD", or null when no key holds a readable date.
 */
export function chunkModified(metadata: ChunkType['metadata']): string | null {
  for (const key of DATE_KEYS) {
    const value = metadata?.[key];
    if (typeof value !== 'string' || !value.trim()) continue;
    const day = /^(\d{4}-\d{2}-\d{2})$/.exec(value.trim());
    if (day) return day[1];
    const moment = new Date(value.trim());
    if (!Number.isNaN(moment.getTime()))
      return moment.toISOString().slice(0, 10);
  }
  return null;
}

/**
 * The document's author, several joined by ", ", on one line.
 *
 * @param metadata The chunk's metadata.
 * @returns The author, or null.
 */
export function chunkAuthor(metadata: ChunkType['metadata']): string | null {
  const value = metadata?.author;
  const author = Array.isArray(value)
    ? value.map(cleanText).filter(Boolean).join(', ')
    : cleanText(value);
  return author || null;
}

/**
 * The chunk's document as its source's file tree names it: its path, else an
 * older chunk's `file_path` or `source`, else its file name. Kept as stored
 * (an upload's name can hold a double space), since the host looks the file
 * up by it; only a blank value is skipped.
 *
 * @param metadata The chunk's metadata.
 * @returns The path or name, or null.
 */
export function chunkDocument(metadata: ChunkType['metadata']): string | null {
  for (const key of ['path', 'file_path', 'source', 'filename']) {
    const value = metadata?.[key];
    if (typeof value === 'number') return String(value);
    if (typeof value === 'string' && value.trim()) return value;
  }
  return null;
}

/**
 * The file a hand-added chunk was added to, by name: its stamped `filename`,
 * else the last segment of its `path`, `file_path` or of the `source` it was
 * added under. An add outside any file sends the source's own name as
 * `source`: that is no file.
 *
 * @param metadata The chunk's metadata.
 * @param sourceName The source's name.
 * @returns The file name, or null.
 */
export function addedToFile(
  metadata: ChunkType['metadata'] | undefined,
  sourceName?: string,
): string | null {
  const name = (value: unknown) =>
    typeof value === 'string' && value.trim()
      ? value.trim().split('/').pop() || null
      : null;
  const source = metadata?.source;
  return (
    name(metadata?.filename) ??
    name(metadata?.path) ??
    name(metadata?.file_path) ??
    (source !== sourceName ? name(source) : null)
  );
}

/**
 * Whether a chunk was added by hand outside any file (its tile says "No
 * file"): it has no document to name or to open.
 *
 * @param metadata The chunk's metadata.
 * @param sourceName The source's name.
 */
export function addedOutsideFile(
  metadata: ChunkType['metadata'] | undefined,
  sourceName?: string,
): boolean {
  return (
    metadata?.chunk_origin === 'manual' &&
    addedToFile(metadata, sourceName) === null
  );
}

/**
 * The title answers cite the chunk by: its own, else its file's name, as the
 * model reads it (`retriever/labels.py` `display_title`).
 *
 * @param metadata The chunk's metadata.
 * @returns The title, or null when the chunk names neither.
 */
export function chunkTitle(metadata: ChunkType['metadata']): string | null {
  const title = cleanText(metadata?.title);
  if (title) return title;
  for (const key of ['filename', 'file_name', 'path', 'source']) {
    const name = cleanText(metadata?.[key])
      .replace(/\/+$/, '')
      .split('/')
      .pop();
    if (name) return name;
  }
  return null;
}

/**
 * The chunk's document's web address, when it is an http(s) one: anything
 * else (a `javascript:` URL written through the chunk API) is never a link.
 * A user name and password in it are dropped, as the document panel's link
 * drops them (`web_link` in `api/user/sources/documents.py`).
 *
 * @param metadata The chunk's metadata.
 * @returns The address, or null.
 */
export function chunkLink(metadata: ChunkType['metadata']): string | null {
  const value = metadata?.url;
  if (typeof value !== 'string') return null;
  try {
    const url = new URL(value.trim());
    if (url.protocol !== 'https:' && url.protocol !== 'http:') return null;
    if (!url.username && !url.password) return value.trim();
    url.username = '';
    url.password = '';
    return url.href;
  } catch {
    return null;
  }
}

/** What a chunk card shows when the token count is genuinely unknown. */
export const UNKNOWN_TOKEN_COUNT = '-';

/**
 * Render a chunk's token count for display.
 *
 * The backend fills the count in for chunks that were indexed without one, but
 * stores round-trip metadata types differently: pgvector keeps JSON numbers
 * while other backends hand the same value back as a string. Both are counts,
 * so both get the UI language's thousands separators; only a missing or unusable value falls
 * back to a dash.
 */
export function formatChunkTokens(metadata: ChunkType['metadata']): string {
  const raw = metadata?.token_count;
  const count = typeof raw === 'string' ? Number(raw.trim()) : raw;
  if (typeof count !== 'number' || !Number.isFinite(count) || count <= 0) {
    return UNKNOWN_TOKEN_COUNT;
  }
  return formatCount(count);
}

/**
 * The chunk count beside the search and in the byline: short where the
 * language has a short form ("1.2K", "1,2 тыс.", "150万"), grouped digits where
 * it has none (de and ja below 10,000: "1.234").
 *
 * @param total The chunk count.
 * @param language An app language code; defaults to the current one.
 * @returns The formatted count.
 */
export function abbreviateCount(
  total: number,
  language: string = i18next.language,
): string {
  return new Intl.NumberFormat(intlLocale(language), {
    notation: 'compact',
    useGrouping: 'always',
  }).format(total);
}

/**
 * The text a chunk tile previews: the stored text with markdown heading
 * markers stripped, table-of-contents dot leaders collapsed to "…", runs of
 * whitespace folded and line breaks joined with " · ". Display only; the
 * stored text and the editor keep the original.
 */
export function chunkPreviewText(text: string): string {
  return (text ?? '')
    .split(/\r?\n/)
    .map((line) =>
      line
        .replace(/^\s*#+\s*/, '')
        .replace(/\.{4,}/g, ' … ')
        .replace(/[ \t]+/g, ' ')
        .trim(),
    )
    .filter(Boolean)
    .join(' · ');
}
