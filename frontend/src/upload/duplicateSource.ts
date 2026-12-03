/**
 * The source a refused request's selection already is. Adding a remote
 * source (`/api/remote`, a connection's setup) answers 409 with
 * `code: "duplicate_source"` and `source: {id, name, type}` when the owner
 * already has a source of the same folder, repository, bucket or site.
 */
export type DuplicateSource = {
  id: string;
  name: string;
  /** The source's type, which tells which sync to ask for. */
  type?: string;
};

/** The `code` of the refusal. */
export const DUPLICATE_SOURCE_CODE = 'duplicate_source';

/**
 * Reads the existing source out of a refused request's JSON.
 *
 * @param data The response's parsed body.
 * @returns The source, or null for any other answer.
 */
export function duplicateSourceOf(data: unknown): DuplicateSource | null {
  if (!data || typeof data !== 'object') return null;
  const body = data as { code?: unknown; source?: unknown };
  if (body.code !== DUPLICATE_SOURCE_CODE) return null;
  const source = body.source as {
    id?: unknown;
    name?: unknown;
    type?: unknown;
  } | null;
  if (!source || typeof source.id !== 'string' || !source.id) return null;
  return {
    id: source.id,
    name: typeof source.name === 'string' ? source.name : '',
    ...(typeof source.type === 'string' && source.type
      ? { type: source.type }
      : {}),
  };
}
