import { createContext, useCallback, useContext } from 'react';
import { useSelector } from 'react-redux';

import conversationService from '../api/services/conversationService';
import { selectToken } from '../preferences/preferenceSlice';
import { type AnswerSegment, getAnswerSegments } from './answerSegments';
import type { ToolCallsType } from './types';
import { type VisualBlock, visualMarkdown, visualText } from './visualText';

/** What the server keeps of a visual. With `off` it sends text, not the page. */
export type VisualPage =
  | { mode: 'on' | 'no_scripts'; html: string }
  | { mode: 'off'; blocks: VisualBlock[] };

/** The link a shared chat was opened with; it also opens the chat's visuals. */
export const ShareTokenContext = createContext<string | undefined>(undefined);

/** Reads a visual's page; rejects when it can't be read. */
export function useReadVisual() {
  const token = useSelector(selectToken);
  const shareToken = useContext(ShareTokenContext);
  return useCallback(
    async (id: string): Promise<VisualPage> => {
      const response = await conversationService.getVisual(
        id,
        token,
        shareToken,
      );
      if (!response.ok) throw new Error();
      return (await response.json()).visual;
    },
    [token, shareToken],
  );
}

/**
 * An answer with each of its visuals as Markdown, where the answer shows it. A
 * visual that says nothing in words, or can't be read, is its title.
 */
export async function answerMarkdown(
  answer: {
    response?: string;
    thought?: string;
    tool_calls?: ToolCallsType[];
    segments?: AnswerSegment[];
  },
  readVisual: (id: string) => Promise<VisualPage>,
): Promise<string> {
  const parts: (string | Promise<string>)[] = [];
  let text = '';
  for (const segment of getAnswerSegments(answer)) {
    if (segment.kind === 'text') text += segment.text;
    if (segment.kind !== 'tool') continue;
    const visual = answer.tool_calls?.find(
      (call) => call.call_id === segment.call_id,
    )?.visual;
    if (!visual) continue;
    const said = readVisual(visual.id).then(
      (page) =>
        visualMarkdown(
          page.mode === 'off' ? page.blocks : visualText(page.html),
        ),
      () => '',
    );
    parts.push(
      text,
      said.then(
        (markdown) =>
          markdown || visualMarkdown([{ kind: 'text', text: visual.title }]),
      ),
    );
    text = '';
  }
  return (await Promise.all([...parts, text]))
    .map((part) => part.trim())
    .filter(Boolean)
    .join('\n\n');
}
