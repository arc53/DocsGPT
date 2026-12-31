import { SHOW_VISUAL } from '../utils/toolUtils';
import {
  type Query,
  TERMINATED_RESPONSE_PLACEHOLDER,
} from './conversationModels';
import type { ToolCallsType } from './types';

/** Whether a call draws a visual in the answer. */
export const isVisualCall = (call: Pick<ToolCallsType, 'tool_name'>) =>
  call.tool_name === SHOW_VISUAL;

/** Whether one of an answer's calls drew a visual. */
export const hasVisual = (calls: Pick<ToolCallsType, 'visual'>[] | undefined) =>
  !!calls?.some((call) => call.visual);

/** Whether a turn holds a part of its answer: a visual, or more than blanks. */
export const hasAnswerPart = ({
  response,
  tool_calls,
}: Pick<Query, 'response' | 'tool_calls'>) =>
  hasVisual(tool_calls) ||
  (response !== TERMINATED_RESPONSE_PLACEHOLDER && !!response?.trim());

/**
 * Notes on a turn that the model has begun to write a visual, until the
 * stream's next event.
 *
 * @param query The turn as it is now.
 * @param update Changes the turn; only called when something changes.
 */
export function noteVisualStart(
  event: { type?: string; data?: Pick<ToolCallsType, 'tool_name'> },
  query: Query | undefined,
  update: (change: Pick<Query, 'drawingVisual'>) => void,
): void {
  const drawingVisual =
    event.type === 'tool_call_started' &&
    !!event.data &&
    isVisualCall(event.data);
  if (query && !!query.drawingVisual !== drawingVisual)
    update({ drawingVisual });
}
