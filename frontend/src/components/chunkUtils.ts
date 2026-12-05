/**
 * Pure helpers for the chunk cards in the source viewer. Kept free of React so
 * the formatting rules are unit-testable in isolation.
 */

import i18next from 'i18next';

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
