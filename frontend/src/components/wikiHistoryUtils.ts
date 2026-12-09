import { personLabel } from '../utils/personLabel';
import type { WikiPageNode } from './wikiViewerUtils';

/** One revision of a wiki page, as `GET /wiki/revisions` lists it (`content` only when read on its own). */
export interface WikiRevisionNode {
  id: string;
  page_id: string;
  path: string;
  version: number;
  action: 'create' | 'edit' | 'rename' | 'delete' | 'restore';
  title?: string | null;
  /**
   * The person (a user id); none for a widget or API-key edit, and none for
   * someone the reader doesn't know (a shared wiki's other editors).
   */
  actor?: string | null;
  /** The name the app shows for `actor` (their email), when it has one; none when `actor` is. */
  actor_name?: string | null;
  /** `human`, `agent`, `widget`, `api_key` or `conversion`; none on a revision the upgrade seeded. */
  channel?: string | null;
  agent?: { id: string; name?: string | null } | null;
  conversation_id?: string | null;
  restored_from?: string | null;
  /** A converted page's originals. */
  origin_documents?: { title?: string; path?: string }[];
  created_at?: string | null;
  content?: string;
}

type Translate = (key: string, opts?: Record<string, unknown>) => string;

const KEY = 'settings.sources.wiki';

/** The past-tense key of each action. */
const ACTION_KEY: Record<WikiRevisionNode['action'], string> = {
  create: 'created',
  edit: 'edited',
  rename: 'renamed',
  delete: 'deleted',
  restore: 'restored',
};

/**
 * Who made a revision, as the page stamp names them: the agent for its own
 * edit, "Support Bot (widget)" for a widget or API-key run, "you" or the
 * person's name for a human. Null when the revision names nobody.
 */
function revisionWho(
  revision: WikiRevisionNode,
  readerId: string | undefined,
  t: Translate,
): string | null {
  const agentName = revision.agent?.name?.trim() || null;
  const noEscape = { interpolation: { escapeValue: false } };
  switch (revision.channel) {
    case 'agent':
      return agentName ?? t(`${KEY}.stamp.agent`);
    case 'widget':
    case 'api_key':
      return t(
        `${KEY}.stamp.${revision.channel === 'widget' ? 'widget' : 'apiKey'}`,
        { name: agentName ?? t(`${KEY}.stamp.agent`), ...noEscape },
      );
    default:
      return personLabel(
        revision.actor
          ? { user_id: revision.actor, label: revision.actor_name }
          : null,
        { readerId, you: t(`${KEY}.stamp.you`) },
      );
  }
}

/**
 * A revision's row title: "Edited by Lena Fischer", "Restored v1 by you",
 * "Converted from a source". A revision that names nobody (one the upgrade
 * seeded) reads just "Edited", never "unknown".
 *
 * @param revision The revision.
 * @param revisions The page's listed revisions, to find the version a restore copied.
 * @param readerId The reader's user id.
 * @param t The translator.
 * @returns The label.
 */
export function revisionLabel(
  revision: WikiRevisionNode,
  revisions: WikiRevisionNode[],
  readerId: string | undefined,
  t: Translate,
): string {
  if (revision.channel === 'conversion') return t(`${KEY}.stamp.conversion`);
  const who = revisionWho(revision, readerId, t);
  const noEscape = { interpolation: { escapeValue: false } };
  if (revision.action === 'edit' && who) {
    return t(`${KEY}.stamp.editedBy`, { who, ...noEscape });
  }
  let key = ACTION_KEY[revision.action] ?? 'edited';
  const opts: Record<string, unknown> = {};
  if (revision.action === 'restore') {
    const source = revisions.find((r) => r.id === revision.restored_from);
    if (source) {
      key = 'restoredVersion';
      opts.version = source.version;
    }
  }
  if (who) {
    opts.who = who;
    return t(`${KEY}.history.action.${key}By`, { ...opts, ...noEscape });
  }
  return Object.keys(opts).length
    ? t(`${KEY}.history.action.${key}`, opts)
    : t(`${KEY}.history.action.${key}`);
}

/**
 * What a revision's row adds after its date and version: the path a rename
 * came from, and a conversion's original documents (title, else path).
 *
 * @param revision The revision.
 * @param revisions The page's listed revisions, newest first.
 * @returns `fromPath` (or null) and `origins`.
 */
export function revisionDetail(
  revision: WikiRevisionNode,
  revisions: WikiRevisionNode[],
): { fromPath: string | null; origins: string[] } {
  let fromPath: string | null = null;
  if (revision.action === 'rename') {
    const index = revisions.findIndex((r) => r.id === revision.id);
    const before = index >= 0 ? revisions[index + 1] : undefined;
    if (before && before.path !== revision.path) fromPath = before.path;
  }
  const origins = (revision.origin_documents ?? [])
    .map((doc) => doc.title?.trim() || doc.path?.trim() || '')
    .filter(Boolean);
  return { fromPath, origins };
}

export type RestoreOutcome =
  | { status: 'restored'; page: WikiPageNode | null }
  | { status: 'conflict' }
  | { status: 'forbidden' }
  | { status: 'error' };

interface WikiRestoreService {
  restoreWikiRevision: (
    sourceId: string,
    revisionId: string,
    data: { expected_version?: number },
    token: string | null,
  ) => Promise<Response>;
}

/**
 * Restore a revision: a new write, checked against the version the reader
 * opened (0 for a deleted page, which comes back at its old path, so a page
 * someone brought back meanwhile is a conflict).
 *
 * @param service The user service.
 * @param sourceId The wiki source.
 * @param revisionId The revision to restore.
 * @param expectedVersion The open page's version, 0 for a deleted page, or undefined for no check.
 * @param token The session token.
 * @returns The outcome; `conflict` when the page changed since, or its path is taken.
 */
export async function restoreWikiRevision(
  service: WikiRestoreService,
  sourceId: string,
  revisionId: string,
  expectedVersion: number | undefined,
  token: string | null,
): Promise<RestoreOutcome> {
  const response = await service.restoreWikiRevision(
    sourceId,
    revisionId,
    expectedVersion !== undefined ? { expected_version: expectedVersion } : {},
    token,
  );
  if (response.ok) {
    const data = await response.json();
    return { status: 'restored', page: data?.page ?? null };
  }
  if (response.status === 409) return { status: 'conflict' };
  if (response.status === 403) return { status: 'forbidden' };
  return { status: 'error' };
}
