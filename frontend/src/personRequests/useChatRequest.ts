import { useCallback, useState } from 'react';
import { useSelector } from 'react-redux';

import { useDeadlineClock } from '../hooks/useDeadlineClock';
import { selectToken } from '../preferences/preferenceSlice';
import { readerIdFromToken } from '../utils/personLabel';
import {
  type ChatRequestView,
  isCardView,
  isWaiting,
  mergeDetail,
} from './chatRequest';
import { usePersonRequest } from './usePersonRequest';

/**
 * The request a chat message stopped at, kept current. While the message's
 * record says it is open, its detail is read (who may answer or cancel it)
 * and follows the `request.*` events, so an answer given elsewhere turns the
 * card into its record without a reload. A settled record, an outside
 * caller's minimal view, or `live: false` reads nothing.
 *
 * Args:
 *   view: The request on the message.
 *   live: The view may read the request (the chat; not a share or a preview).
 */
export function useChatRequest(
  view: ChatRequestView | undefined,
  live: boolean,
) {
  const token = useSelector(selectToken);
  const id =
    live && view && isCardView(view) && view.status === 'open'
      ? (view.id ?? null)
      : null;
  const { request, load, refreshFailed, pending, reload, answer, cancel } =
    usePersonRequest(id);
  // The request answered from this message: its record and its step read
  // "You answered", even with no token to read the reader's id from.
  const [answeredFor, setAnsweredFor] = useState<string | null>(null);
  const answerHere = useCallback(
    async (...args: Parameters<typeof answer>) => {
      const refusal = await answer(...args);
      if (!refusal && id) setAnsweredFor(id);
      return refusal;
    },
    [answer, id],
  );
  const merged = view ? mergeDetail(view, request) : undefined;
  // Read again when the deadline passes, so the card stops offering answers.
  const now = useDeadlineClock([
    merged?.status === 'open' ? merged.deadline : null,
  ]);
  return {
    /** The request as shown: the record, brought up to date. */
    view: merged,
    /** The detail, once read. */
    detail: request,
    load: id ? load : null,
    /** Reading it again failed: the card may be out of date. */
    refreshFailed: Boolean(id) && refreshFailed,
    reload,
    /** Still waiting for its answer (open and before its deadline). */
    waiting: isWaiting(merged, now),
    pending,
    answer: answerHere,
    cancel,
    /** Answered from this message. */
    answeredHere: Boolean(view?.id) && answeredFor === view?.id,
    // Only a bubble with a request needs it: no JWT decode per stream chunk.
    readerId: view ? readerIdFromToken(token) : undefined,
  };
}

export type ChatRequest = ReturnType<typeof useChatRequest>;
