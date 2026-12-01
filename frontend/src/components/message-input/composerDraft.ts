import type { Attachment } from '../../upload/uploadSlice';
import { readerIdFromToken } from '../../utils/personLabel';

// An unsent message is kept for a week. Long enough to come back to a
// half-written prompt after a weekend, short enough that a forgotten draft
// does not reappear months later.
export const DRAFT_TTL_MS = 7 * 24 * 60 * 60 * 1000;

const DRAFT_STORAGE_PREFIX = 'docsgpt.composerDraft:';
const NEW_CHAT_PREFIX = 'new:';

export interface ComposerDraft {
  text: string;
  attachments: Attachment[];
  savedAt: number;
}

/**
 * The storage key of the draft for one chat.
 *
 * Args:
 *   token: The auth token; drafts are kept per user, like the stored workspace.
 *   conversationId: The open chat, or null for a new chat.
 *   agentId: The agent of a new chat, if any.
 *
 * Returns:
 *   The key under which the chat's draft is stored.
 */
export function composerDraftKey({
  token,
  conversationId,
  agentId,
}: {
  token: string | null | undefined;
  conversationId: string | null;
  agentId?: string;
}): string {
  // Encoded, so the user part never holds the ``:`` that ends it.
  const user = encodeURIComponent(readerIdFromToken(token) ?? '');
  const chat = conversationId ?? `${NEW_CHAT_PREFIX}${agentId ?? ''}`;
  return `${DRAFT_STORAGE_PREFIX}${user}:${chat}`;
}

function parseComposerDraftKey(
  key: string,
): { user: string; chat: string } | null {
  if (!key.startsWith(DRAFT_STORAGE_PREFIX)) return null;
  const rest = key.slice(DRAFT_STORAGE_PREFIX.length);
  const end = rest.indexOf(':');
  if (end === -1) return null;
  return { user: rest.slice(0, end), chat: rest.slice(end + 1) };
}

/**
 * Whether a composer that stays mounted while its key changes from ``from``
 * to ``to`` is a new chat getting its id from the server, so its draft
 * moves along. Any other change (another chat, another reader) opens that
 * key's own draft instead.
 *
 * Args:
 *   from: The key the composer was saving under.
 *   to: The composer's new key.
 */
export function canMoveComposerDraft(from: string, to: string): boolean {
  const before = parseComposerDraftKey(from);
  const after = parseComposerDraftKey(to);
  return (
    before !== null &&
    after !== null &&
    before.user === after.user &&
    before.chat.startsWith(NEW_CHAT_PREFIX) &&
    !after.chat.startsWith(NEW_CHAT_PREFIX) &&
    // A chat the server just created has no draft yet.
    loadComposerDraft(to) === null
  );
}

/**
 * The attachments that belong to the chat of ``key``: those attached there.
 * A file attached where no chat keeps drafts (an agent preview, a shared
 * chat) has no owner and belongs to no chat.
 *
 * Args:
 *   attachments: The composer's attachments, of every chat.
 *   key: A key from ``composerDraftKey``.
 *   moved: New-chat keys whose draft moved to a server-assigned id, mapped
 *     to that id's key; their files belong to it.
 */
export function attachmentsForDraft(
  attachments: Attachment[],
  key: string,
  moved: Readonly<Record<string, string>> = {},
): Attachment[] {
  return attachments.filter(
    (a) => !!a.draftKey && (a.draftKey === key || moved[a.draftKey] === key),
  );
}

/** The attachments worth keeping: uploaded and known to the server. */
function keptAttachments(attachments: Attachment[]): Attachment[] {
  return attachments
    .filter((a) => a.status === 'completed' && a.attachmentId)
    .map((a) => ({
      id: a.id,
      fileName: a.fileName,
      progress: 100,
      status: 'completed' as const,
      taskId: a.taskId,
      attachmentId: a.attachmentId,
      token_count: a.token_count,
      mimeType: a.mimeType,
      extractionStatus: a.extractionStatus,
    }));
}

/**
 * The draft stored under ``key``, or null if there is none or it expired.
 *
 * Args:
 *   key: A key from ``composerDraftKey``.
 *   now: The current time in milliseconds.
 */
export function loadComposerDraft(
  key: string,
  now: number = Date.now(),
): ComposerDraft | null {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const draft = JSON.parse(raw) as Partial<ComposerDraft>;
    if (
      typeof draft.text !== 'string' ||
      !Array.isArray(draft.attachments) ||
      typeof draft.savedAt !== 'number' ||
      now - draft.savedAt > DRAFT_TTL_MS
    ) {
      localStorage.removeItem(key);
      return null;
    }
    return draft as ComposerDraft;
  } catch {
    return null;
  }
}

/**
 * Store the composer's text and uploaded attachments under ``key``, or
 * remove the draft when there is nothing left to keep (after a send).
 *
 * Args:
 *   key: A key from ``composerDraftKey``.
 *   text: The text in the composer.
 *   attachments: The composer's attachments; only uploaded ones are kept.
 *   now: The current time in milliseconds.
 *
 * Returns:
 *   False when storage refused the write, so nothing was kept.
 */
export function saveComposerDraft(
  key: string,
  text: string,
  attachments: Attachment[],
  now: number = Date.now(),
): boolean {
  try {
    // Files of another chat never go into this draft.
    const own = attachments.filter((a) => !a.draftKey || a.draftKey === key);
    const kept = keptAttachments(own);
    if (!text.trim() && kept.length === 0) {
      localStorage.removeItem(key);
      return true;
    }
    const draft: ComposerDraft = { text, attachments: kept, savedAt: now };
    localStorage.setItem(key, JSON.stringify(draft));
    return true;
  } catch {
    // Storage full or blocked: the draft lasts until the page goes.
    return false;
  }
}

/**
 * Add a file that finished uploading to the draft of the chat it was
 * attached to, while another chat is open.
 *
 * Args:
 *   key: The key of the chat the file was attached to.
 *   attachment: The uploaded file.
 *   now: The current time in milliseconds.
 *
 * Returns:
 *   False when storage refused the write.
 */
export function addToComposerDraft(
  key: string,
  attachment: Attachment,
  now: number = Date.now(),
): boolean {
  const draft = loadComposerDraft(key, now);
  const others = (draft?.attachments ?? []).filter(
    (a) => a.id !== attachment.id,
  );
  return saveComposerDraft(
    key,
    draft?.text ?? '',
    [...others, attachment],
    now,
  );
}

/** Remove a draft, e.g. when a new chat's draft moves to its assigned id. */
export function removeComposerDraft(key: string): void {
  try {
    localStorage.removeItem(key);
  } catch {
    // Storage blocked: nothing was stored either.
  }
}

/**
 * Remove every expired draft, so drafts of chats never opened again do not
 * stay in storage.
 *
 * Args:
 *   now: The current time in milliseconds.
 */
export function pruneComposerDrafts(now: number = Date.now()): void {
  try {
    const keys: string[] = [];
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (key?.startsWith(DRAFT_STORAGE_PREFIX)) keys.push(key);
    }
    keys.forEach((key) => loadComposerDraft(key, now));
  } catch {
    // Storage blocked: there is nothing to prune.
  }
}
