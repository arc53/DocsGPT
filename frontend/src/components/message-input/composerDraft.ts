import type { Attachment } from '../../upload/uploadSlice';
import { readerIdFromToken } from '../../utils/personLabel';

// An unsent message is kept for a week. Long enough to come back to a
// half-written prompt after a weekend, short enough that a forgotten draft
// does not reappear months later.
export const DRAFT_TTL_MS = 7 * 24 * 60 * 60 * 1000;

const DRAFT_STORAGE_PREFIX = 'docsgpt.composerDraft:';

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
  const user = readerIdFromToken(token) ?? '';
  const chat = conversationId ?? `new:${agentId ?? ''}`;
  return `${DRAFT_STORAGE_PREFIX}${user}:${chat}`;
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
 */
export function saveComposerDraft(
  key: string,
  text: string,
  attachments: Attachment[],
  now: number = Date.now(),
): void {
  try {
    const kept = keptAttachments(attachments);
    if (!text.trim() && kept.length === 0) {
      localStorage.removeItem(key);
      return;
    }
    const draft: ComposerDraft = { text, attachments: kept, savedAt: now };
    localStorage.setItem(key, JSON.stringify(draft));
  } catch {
    // Storage full or blocked: the draft lasts until the page goes.
  }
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
