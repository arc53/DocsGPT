import { expect, it, vi } from 'vitest';

import { answerMarkdown, type VisualPage } from './visualPage';
import type { ToolCallsType } from './types';

const call = (id: string, visual = true): ToolCallsType => ({
  tool_name: visual ? 'show_visual' : 'search',
  action_name: visual ? 'show_visual' : 'search',
  call_id: id,
  arguments: {},
  status: 'completed',
  ...(visual && { visual: { id: `v-${id}`, title: `Title ${id}` } }),
});
const pages: Record<string, VisualPage> = {
  'v-a': {
    mode: 'on',
    html: '<table></table><script>fill()</script>',
    blocks: [
      {
        kind: 'table',
        rows: [
          [
            { text: 'Month', head: true },
            { text: 'Fee', head: true },
          ],
          [
            { text: 'Jan', head: false },
            { text: '4', head: false },
          ],
        ],
      },
    ],
  },
  'v-b': { mode: 'off', blocks: [{ kind: 'text', text: 'Paid' }] },
  'v-c': { mode: 'no_scripts', html: '<svg></svg>', blocks: [] },
};
const read = vi.fn(async (id: string) => {
  if (!pages[id]) throw new Error();
  return pages[id];
});
const TABLE = '| Month | Fee |\n| --- | --- |\n| Jan | 4 |';

it('puts each visual where the answer shows it', async () => {
  const markdown = await answerMarkdown(
    {
      response: 'Before it. And after.',
      thought: 'Hm',
      tool_calls: [call('s', false), call('a'), call('b')],
      segments: [
        { kind: 'thought', text: 'Hm' },
        { kind: 'text', text: 'Before ' },
        { kind: 'tool', call_id: 's' },
        { kind: 'text', text: 'it. ' },
        { kind: 'tool', call_id: 'a' },
        { kind: 'text', text: 'And after.' },
        { kind: 'tool', call_id: 'b' },
      ],
    },
    read,
  );
  expect(markdown).toBe(`Before it.\n\n${TABLE}\n\nAnd after.\n\nPaid`);
});

it('gives the title of a visual without words, and of one that is gone', async () => {
  const gone = call('gone');
  gone.visual!.title = '![Fees](//a.example)';
  expect(
    await answerMarkdown({ response: '', tool_calls: [call('c'), gone] }, read),
  ).toBe('Title c\n\n!\\[Fees](//a.example)');
});
