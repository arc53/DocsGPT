import type { PayloadAction } from '@reduxjs/toolkit';

import type { ConversationState } from './conversationModels';
import { lastShownIndex } from './shownQueries';
import type { ToolCallsType } from './types';

/**
 * The early tool_call events draw the cards. Only tool_calls_pending, sent
 * once the pause has been saved, knows its deadline. Keep the call details
 * and segment order intact, including when replaying a reconnected stream.
 */
export function pauseForToolActions(
  state: Pick<ConversationState, 'queries' | 'status'>,
  action: PayloadAction<{
    index: number;
    pending?: Pick<ToolCallsType, 'call_id' | 'expires_at'>[];
  }>,
) {
  const { index, pending } = action.payload;
  const calls = state.queries[index]?.tool_calls;
  if (calls && Array.isArray(pending)) {
    for (const entry of pending) {
      if (typeof entry?.expires_at !== 'string') continue;
      const call = calls.find((c) => c.call_id === entry.call_id);
      if (call) call.expires_at = entry.expires_at;
    }
  }
  state.status = 'awaiting_tool_actions';
}

/** All the cards that need a decision for this turn to resume. */
export const needsDecision = (call: ToolCallsType): boolean =>
  call.status === 'awaiting_approval' || call.status === 'awaiting_answer';

/** Only ordinary approvals can be decided in bulk. */
export const canApproveAll = (call: ToolCallsType): boolean =>
  call.status === 'awaiting_approval' &&
  !call.connection_required &&
  !call.local_decision;

/** A pause has one deadline for every card. No deadline is inferred for legacy streams. */
export const pauseExpired = (
  calls: ToolCallsType[] | undefined,
  now: number,
): boolean =>
  !!calls?.some(
    (call) => needsDecision(call) && Date.parse(call.expires_at ?? '') <= now,
  );

/** Show the same outcome as a retired pause while waiting for the server sweep. */
export function expireToolPause(
  state: Pick<ConversationState, 'queries' | 'status'>,
  action: PayloadAction<number>,
) {
  const turn = state.queries[lastShownIndex(state.queries)];
  if (
    state.status === 'loading' ||
    !pauseExpired(turn?.tool_calls, action.payload)
  )
    return;
  turn.tool_calls?.forEach((call) => {
    if (!needsDecision(call)) return;
    call.status = 'denied';
    call.not_run = 'expired';
    delete call.local_decision;
  });
  // A previous refusal is no longer retryable. Keep the text and completed calls.
  delete turn.error;
  delete turn.errorCode;
  delete turn.errorParams;
  state.status = 'idle';
}
