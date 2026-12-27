import { describe, expect, it } from 'vitest';

import { FlowItem, isNarration, layoutAnswer } from './answerLayout';
import { AnswerSegment } from './answerSegments';
import { ToolCallsType } from './types';

const call = (
  id: string,
  overrides: Partial<ToolCallsType> = {},
): ToolCallsType => ({
  tool_name: 'todo_list',
  action_name: 'todo_list',
  call_id: id,
  arguments: {},
  status: 'completed',
  ...overrides,
});

const tool = (id: string): AnswerSegment => ({ kind: 'tool', call_id: id });
const text = (value: string): AnswerSegment => ({ kind: 'text', text: value });
const thought = (value: string): AnswerSegment => ({
  kind: 'thought',
  text: value,
});

const layout = (
  steps: AnswerSegment[],
  calls: ToolCallsType[],
  isStreaming = false,
) =>
  layoutAnswer(steps, new Map(calls.map((c) => [c.call_id, c])), isStreaming);

// A compact picture of the layout: kinds, with a group's entries inline.
const shape = (items: FlowItem[]) =>
  items.map((item) =>
    item.kind === 'group'
      ? `group(${item.entries.map((entry) => entry.kind).join(',')})`
      : item.kind,
  );

describe('layoutAnswer', () => {
  const calls = ['a', 'b', 'c', 'd'].map((id) => call(id));

  it('groups three or more steps in a row', () => {
    expect(
      shape(
        layout(
          [thought('plan'), tool('a'), tool('b'), tool('c'), text('Done.')],
          calls,
        ),
      ),
    ).toEqual(['thought', 'group(call,call,call)', 'text']);
  });

  it('hides a failed visual once the model has drawn it after all', () => {
    const failed = call('v', { tool_name: 'show_visual', status: 'error' });
    const drawn = call('w', {
      tool_name: 'show_visual',
      visual: { id: 'v1', title: 'Fees' },
    });
    expect(layout([tool('v'), tool('w')], [failed, drawn])).toEqual([
      { kind: 'call', call: drawn, index: 1 },
    ]);
    expect(layout([tool('w'), tool('v')], [failed, drawn])).toHaveLength(2);
  });

  it('hides a visual that the model writes as Mermaid in its reply instead', () => {
    const moved = call('v', {
      tool_name: 'show_visual',
      status: 'error',
      error_type: 'mermaid_in_reply',
    });
    const reply = text('Here it is:\n```mermaid\nflowchart TD\n```');
    expect(shape(layout([tool('v'), reply], [moved]))).toEqual(['text']);

    // Until it has written it, and never when it hasn't.
    expect(layout([tool('v')], [moved], true)).toEqual([]);
    expect(layout([tool('v')], [moved])).toHaveLength(1);
    expect(layout([tool('v'), text('Here it is.')], [moved])).toHaveLength(2);
  });

  it('keeps a visual out of the group, and a failed one too', () => {
    const visual = (id: string, status: ToolCallsType['status']) =>
      call(id, { tool_name: 'show_visual', status });
    const drawn = [calls[0], calls[1], visual('v', 'completed'), calls[2]];
    const failed = [calls[0], calls[1], visual('v', 'error'), calls[2]];
    const steps = [tool('a'), tool('b'), tool('v'), tool('c')];
    expect(shape(layout(steps, drawn))).toEqual(Array(4).fill('call'));
    expect(shape(layout(steps, failed))).toEqual(Array(4).fill('call'));
  });

  it('leaves one or two steps as single rows', () => {
    expect(shape(layout([tool('a'), tool('b'), text('Done.')], calls))).toEqual(
      ['call', 'call', 'text'],
    );
  });

  it('folds short narration and reasoning between steps into the group', () => {
    const items = layout(
      [tool('a'), text('Now step 2:'), tool('b'), thought('hmm'), tool('c')],
      calls,
    );
    expect(shape(items)).toEqual(['group(call,note,call,thought,call)']);
  });

  it('keeps narration that follows the last step outside the group', () => {
    expect(
      shape(
        layout(
          [
            tool('a'),
            tool('b'),
            tool('c'),
            text('Let me check:'),
            thought('x'),
          ],
          calls,
        ),
      ),
    ).toEqual(['group(call,call,call)', 'text', 'thought']);
  });

  it('lets a long passage between steps split the run and stay in the answer', () => {
    const passage = '## Step 1\n\nThe contract ends on 31 December.';
    expect(
      shape(
        layout(
          [tool('a'), tool('b'), tool('c'), text(passage), tool('d')],
          calls,
        ),
      ),
    ).toEqual(['group(call,call,call)', 'text', 'call']);
  });

  it('ends a run at a card that carries actions', () => {
    const withApproval = [
      call('a'),
      call('b'),
      call('x', { status: 'awaiting_approval' }),
      call('c'),
      call('d'),
      call('e'),
    ];
    expect(
      shape(
        layout(
          [tool('a'), tool('b'), tool('x'), tool('c'), tool('d'), tool('e')],
          withApproval,
        ),
      ),
    ).toEqual(['call', 'call', 'call', 'group(call,call,call)']);
  });

  it('treats a wiki write and a scheduler call as cards', () => {
    const cards = [
      call('a'),
      call('w', { tool_name: 'wiki', action_name: 'wiki_create' }),
      call('s', { tool_name: 'scheduler', action_name: 'schedule_task' }),
      call('b'),
    ];
    expect(
      shape(layout([tool('a'), tool('w'), tool('s'), tool('b')], cards)),
    ).toEqual(['call', 'call', 'call', 'call']);
  });

  it('keeps a background job out of a step group: its card carries Cancel', () => {
    const steps = [
      call('a'),
      call('j', { status: 'pending', job_id: 'job-1' }),
      call('b'),
      call('c'),
      call('d'),
    ];
    expect(
      shape(
        layout([tool('a'), tool('j'), tool('b'), tool('c'), tool('d')], steps),
      ),
    ).toEqual(['call', 'call', 'group(call,call,call)']);
  });

  it('turns the notes of a run too short to group back into answer text', () => {
    const items = layout([tool('a'), text('Next:'), tool('b')], calls);
    expect(items.map((item) => item.kind)).toEqual(['call', 'text', 'call']);
  });

  it('drops steps whose call is missing and whitespace between steps', () => {
    expect(
      shape(
        layout(
          [tool('a'), text('\n\n'), tool('gone'), tool('b'), tool('c')],
          calls,
        ),
      ),
    ).toEqual(['group(call,call,call)']);
  });

  it('joins answer text that ends up side by side with a paragraph break', () => {
    const items = layout(
      [text('First.'), tool('gone'), text('Second.')],
      calls,
    );
    expect(items).toEqual([
      { kind: 'text', text: 'First.\n\nSecond.', index: 0 },
    ]);
  });
});

describe('isNarration', () => {
  it('accepts one short paragraph', () => {
    expect(
      isNarration('The crypto API returned 401. Trying a web search:'),
    ).toBe(true);
  });

  it('rejects structure, blank lines and long passages', () => {
    expect(isNarration('## Summary')).toBe(false);
    expect(isNarration('- a list item')).toBe(false);
    expect(isNarration('One.\n\nTwo.')).toBe(false);
    expect(isNarration('x'.repeat(401))).toBe(false);
    expect(isNarration('   ')).toBe(false);
  });
});

describe('layoutAnswer, clarifying questions', () => {
  const ask = (overrides: Partial<ToolCallsType> = {}) =>
    call('ask', {
      tool_name: 'ask_user',
      action_name: 'ask_user',
      status: 'success',
      arguments: {
        message: 'Which one?',
        questions: [{ id: 'q1', text: 'Which quarter?', options: [] }],
      },
      ...overrides,
    });
  const steps = ['a', 'b', 'c', 'd'].map((id) => call(id));

  it('keeps an ask_user call out of a step group, waiting or answered', () => {
    for (const status of ['awaiting_answer', 'success', 'skipped'] as const) {
      const items = layout(
        [tool('a'), tool('b'), tool('ask'), tool('c'), tool('d')],
        [...steps, ask({ status })],
      );
      expect(shape(items)).toEqual(['call', 'call', 'call', 'call', 'call']);
      expect(items[2]).toMatchObject({
        kind: 'call',
        call: { call_id: 'ask' },
      });
    }
  });

  it('hides a question round the server refused', () => {
    const refused = ask({ status: 'error', error_type: 'questions_not_asked' });
    expect(
      shape(
        layout(
          [tool('a'), tool('ask'), tool('b'), tool('c'), text('Done.')],
          [...steps, refused],
        ),
      ),
    ).toEqual(['group(call,call,call)', 'text']);
  });
});
