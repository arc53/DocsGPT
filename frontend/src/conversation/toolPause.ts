import type { PayloadAction } from '@reduxjs/toolkit';

import type { ConversationState } from './conversationModels';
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
