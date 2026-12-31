import { configureStore } from '@reduxjs/toolkit';
import i18n from 'i18next';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { Provider } from 'react-redux';
import { beforeAll, describe, expect, it, vi } from 'vitest';

import en from '../locale/en.json';
import { AnswerSegment } from './answerSegments';
import AnswerFlow from './AnswerFlow';
import { ToolCallDetail } from './StepGroup';
import { ToolCallsType } from './types';

const testI18n = i18n.createInstance();

beforeAll(async () => {
  await testI18n.use(initReactI18next).init({
    lng: 'en',
    fallbackLng: 'en',
    resources: { en: { translation: en } },
  });
});

const search = (overrides: Partial<ToolCallsType> = {}): ToolCallsType => ({
  tool_name: 'brave',
  action_name: 'brave_web_search',
  call_id: 'c1',
  arguments: { query: 'docsgpt setup' },
  status: 'completed',
  ...overrides,
});

const render = (props: {
  message?: string;
  thought?: string;
  toolCalls?: ToolCallsType[];
  segments?: AnswerSegment[];
  isStreaming?: boolean;
  drawingVisual?: boolean;
  suppressStatusLine?: boolean;
}): string =>
  renderToStaticMarkup(
    <I18nextProvider i18n={testI18n}>
      <AnswerFlow
        {...props}
        renderApproval={() => <div>APPROVAL_BAR</div>}
        renderWikiWrite={() => <div>WIKI_CARD</div>}
      />
    </I18nextProvider>,
  );

describe('AnswerFlow', () => {
  it.each([1, 2, 3])(
    'names failed calls and preserves the working code icon for %i calls',
    (count) => {
      const calls = Array.from({ length: count }, (_, i) =>
        search({
          call_id: String(i),
          tool_name: 'code_executor',
          action_name: 'run_code',
          status: i === 2 ? 'completed' : 'error',
          error: i === 2 ? undefined : 'Timed out',
        }),
      );
      const root = document.createElement('div');
      root.innerHTML = render({ toolCalls: calls });
      const marks = root.querySelectorAll('[data-level=danger]');
      expect(marks).toHaveLength(count === 3 ? 3 : count);
      expect(
        root.querySelector('.text-destructive.shrink-0.text-xs'),
      ).toBeNull();
      if (count === 3) {
        const header = root.querySelector('button')!;
        expect(header.textContent).toContain('Tools3');
        expect(header.textContent).toContain('2 failed');
        expect(header.querySelector('[data-level=danger]')).toBeTruthy();
        expect(root.textContent?.match(/Ran code/g)).toHaveLength(3);
      }
    },
  );
  it('offers Reveal secret in the signed webhook link card menu', async () => {
    const store = configureStore({
      reducer: { preference: () => ({ token: null }) },
    });
    const call = search({
      tool_name: 'monitor',
      action_name: 'monitor_create',
      result: {
        monitor_id: 'm-1',
        url: 'https://docs.example.com/api/triggers/trg_abc',
        signature: 'github',
        secret:
          'hidden from you; the user reveals it on the link card in this chat',
      },
    });
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => {
        root.render(
          <Provider store={store}>
            <I18nextProvider i18n={testI18n}>
              <AnswerFlow
                toolCalls={[call]}
                renderApproval={() => null}
                renderWikiWrite={() => null}
              />
            </I18nextProvider>
          </Provider>,
        );
      });
      expect(container.textContent).toContain('Webhook link');
      expect(container.textContent).toContain(
        'https://docs.example.com/api/triggers/trg_abc',
      );
      expect(container.textContent).not.toContain('Reveal secret');
      const menu = container.querySelector('button[aria-haspopup="menu"]')!;
      await act(async () => {
        menu.dispatchEvent(
          new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
        );
      });
      const items = Array.from(document.querySelectorAll('[role="menuitem"]'));
      expect(items.map((item) => item.textContent)).toContain('Reveal secret');
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it('renders the same markup whether the steps arrived live or were fetched', () => {
    const live = render({
      message: 'part one part two',
      thought: 'reasoning here',
      toolCalls: [search()],
      // Live ordering interleaved the tool call with the answer text.
      segments: [
        { kind: 'thought', text: 'reasoning here' },
        { kind: 'tool', call_id: 'c1' },
      ],
    });
    const fetched = render({
      message: 'part one part two',
      thought: 'reasoning here',
      toolCalls: [search()],
    });
    expect(live).toBe(fetched);
  });

  it('keeps the answer in a single bubble with the steps above it', () => {
    const html = render({
      message: 'part one part two',
      toolCalls: [search()],
      segments: [{ kind: 'tool', call_id: 'c1' }],
    });
    expect(html.split('slide-in-from-bottom-1.5').length - 1).toBe(1);
    expect(html.indexOf('Searched the web')).toBeLessThan(
      html.indexOf('part one part two'),
    );
  });

  it('labels a running call in present tense and a finished one in past tense', () => {
    expect(
      render({
        toolCalls: [search({ status: 'pending' })],
        segments: [{ kind: 'tool', call_id: 'c1' }],
        isStreaming: true,
      }),
    ).toContain('Searching the web');
    expect(
      render({
        toolCalls: [search()],
        segments: [{ kind: 'tool', call_id: 'c1' }],
      }),
    ).toContain('Searched the web');
  });

  it('keeps tool arguments and results hidden until expanded', () => {
    const html = render({
      toolCalls: [search({ result: { secret: 'RESULT_BODY' } })],
      segments: [{ kind: 'tool', call_id: 'c1' }],
    });
    expect(html).not.toContain('RESULT_BODY');
  });

  it('routes a call awaiting approval to the approval bar, not a chip', () => {
    const html = render({
      toolCalls: [search({ status: 'awaiting_approval' })],
      segments: [{ kind: 'tool', call_id: 'c1' }],
    });
    expect(html).toContain('APPROVAL_BAR');
    expect(html).not.toContain('Searched the web');
  });

  it('puts reasoning before tool calls for a reloaded conversation', () => {
    const html = render({
      message: 'the answer',
      thought: 'my reasoning',
      toolCalls: [search()],
    });
    expect(html.indexOf('my reasoning')).toBeLessThan(
      html.indexOf('Searched the web'),
    );
    expect(html.indexOf('Searched the web')).toBeLessThan(
      html.indexOf('the answer'),
    );
  });

  it('draws the reasoning icon muted, like the Sources and Tools rows', () => {
    const html = render({ thought: 'my reasoning' });
    expect(html).toMatch(/class="[^"]*lucide-cloud[^"]*text-muted-foreground/);
  });

  it('ignores a step whose call is missing from tool_calls', () => {
    const html = render({
      toolCalls: [],
      segments: [{ kind: 'tool', call_id: 'gone' }],
    });
    expect(html).not.toContain('Searched');
  });

  it('renders steps with no answer text yet', () => {
    const html = render({
      toolCalls: [search({ status: 'pending' })],
      segments: [{ kind: 'tool', call_id: 'c1' }],
      isStreaming: true,
    });
    expect(html).toContain('Searching the web');
    expect(html).not.toContain('slide-in-from-bottom-1.5');
  });
});

describe('calls that never ran', () => {
  const detail = (toolCall: ToolCallsType): string =>
    renderToStaticMarkup(
      <I18nextProvider i18n={testI18n}>
        <ToolCallDetail toolCall={toolCall} />
      </I18nextProvider>,
    );

  it('marks a call the user moved past as not run, not as ran', () => {
    const html = render({
      toolCalls: [search({ status: 'denied', not_run: 'moved_on' })],
      segments: [{ kind: 'tool', call_id: 'c1' }],
    });
    expect(html).not.toContain('APPROVAL_BAR');
    expect(html).toContain('not run');
  });

  it('says why it never ran', () => {
    expect(detail(search({ status: 'denied', not_run: 'moved_on' }))).toContain(
      'Not run: the conversation moved on before this was approved.',
    );
    expect(detail(search({ status: 'denied', not_run: 'expired' }))).toContain(
      'Not run: the approval request expired.',
    );
    expect(detail(search({ status: 'denied' }))).toContain('Denied by user');
  });

  it('shows a refused call as failed with the reason, after a reload too', () => {
    const refused = search({
      status: 'error',
      error: 'memory never receives secrets.',
      result: 'Tool denied: memory never receives secrets.' as never,
    });
    expect(
      render({
        toolCalls: [refused],
        segments: [{ kind: 'tool', call_id: 'c1' }],
      }),
    ).toContain('failed');
    expect(detail(refused)).toContain('memory never receives secrets.');
  });

  it('shows no response for a failed call that gave no reason', () => {
    const html = detail(search({ status: 'error', result: '' as never }));
    expect(html).toContain('Arguments');
    expect(html).not.toContain('Response');
  });
});

describe('a tool script call', () => {
  const detail = (toolCall: ToolCallsType): string =>
    renderToStaticMarkup(
      <I18nextProvider i18n={testI18n}>
        <ToolCallDetail toolCall={toolCall} />
      </I18nextProvider>,
    );

  it('shows its script as code, not as JSON', () => {
    const html = detail(
      search({
        tool_name: 'run_tool_script',
        action_name: 'run_tool_script',
        arguments: { code: 'rows = await list_issues()\nlen(rows)' },
      }),
    );
    expect(html).toContain('rows = await list_issues()\nlen(rows)');
    expect(html).not.toContain('&quot;code&quot;');
  });

  it('leaves a code argument of another tool as JSON', () => {
    const html = detail(search({ arguments: { code: 'x = 1' } }));
    expect(html).toContain('&quot;code&quot;');
  });
});

describe('a code run', () => {
  const code = 'import pandas as pd\nprint(1)';
  const opened = (overrides: Partial<ToolCallsType>) => {
    const root = document.createElement('div');
    root.innerHTML = renderToStaticMarkup(
      <I18nextProvider i18n={testI18n}>
        <ToolCallDetail
          toolCall={search({
            tool_name: 'code_executor',
            action_name: 'run_code',
            arguments: { code, inputs: ['F1'] },
            ...overrides,
          })}
        />
      </I18nextProvider>,
    );
    const titles = [...root.querySelectorAll('span.font-medium')];
    const blocks = [...root.querySelectorAll('pre')];
    return {
      titles: titles.map((node) => node.textContent),
      blocks: blocks.map((node) => node.textContent),
      text: root.textContent,
    };
  };

  it('shows its code and what it printed', () => {
    const run = { files: ['fees.csv'], output: '212 rows\nNordline 3600' };
    expect(opened({ run })).toMatchObject({
      titles: ['Code', 'Result'],
      blocks: [code, run.output],
    });
  });

  it('keeps a long file name within the text column', () => {
    const name = `${'late-fees-'.repeat(20)}.csv`;
    const html = render({
      toolCalls: [
        search({
          tool_name: 'code_executor',
          action_name: 'run_code',
          run: { files: [name], output: '' },
        }),
      ],
      segments: [{ kind: 'tool', call_id: 'c1' }],
    });
    expect(html).toContain(`title="Analyzed ${name}"`);
    expect(html).toContain('max-w-[calc(100%-2.125rem)]');
  });

  it('shows only its code when it printed nothing', () => {
    expect(opened({ run: { files: [], output: '' } })).toMatchObject({
      titles: ['Code'],
      blocks: [code],
    });
  });

  it('shows what a failed run printed, then why it failed', () => {
    const run = { files: [], output: '212 rows', error: "KeyError: 'fee'" };
    expect(opened({ status: 'error', run }).blocks).toEqual([
      code,
      '212 rows',
      "KeyError: 'fee'",
    ]);
  });

  it('says that a run cut off by the end of the answer was stopped', () => {
    expect(opened({ status: 'pending' })).toMatchObject({
      titles: ['Code', 'Result'],
      blocks: [code],
      text: expect.stringContaining('Stopped'),
    });
  });

  it('shows the saved result of a run that has no summary', () => {
    const result = { stdout_tail: '212 rows' };
    expect(opened({ result }).blocks[1]).toContain('"stdout_tail": "212 rows"');
  });
});

describe('AnswerFlow activity indicator', () => {
  const thoughtThenCall: AnswerSegment[] = [
    { kind: 'thought', text: 'reasoning here' },
    { kind: 'tool', call_id: 'c1' },
  ];

  it.each([1, 3])(
    'stops showing progress when the stream ends with a pending call (%i calls)',
    (count) => {
      const toolCalls = Array.from({ length: count }, (_, i) =>
        search({
          call_id: String(i),
          status: i === count - 1 ? 'pending' : 'completed',
        }),
      );
      expect(render({ toolCalls, isStreaming: true })).toContain(
        'data-level="progress"',
      );
      expect(render({ toolCalls, isStreaming: false })).not.toContain(
        'data-level="progress"',
      );
    },
  );

  it('shows the status line once every step has settled', () => {
    const html = render({
      thought: 'reasoning here',
      toolCalls: [search()],
      segments: thoughtThenCall,
      isStreaming: true,
    });
    expect(html).toContain('Thinking…');
  });

  it('leaves the status line out while a call is still running', () => {
    const html = render({
      thought: 'reasoning here',
      toolCalls: [search({ status: 'pending' })],
      segments: thoughtThenCall,
      isStreaming: true,
    });
    expect(html).not.toContain('Thinking…');
    expect(html).toContain('Searching the web');
  });

  it('leaves the status line out while reasoning is the live step', () => {
    const html = render({
      thought: 'reasoning here',
      segments: [{ kind: 'thought', text: 'reasoning here' }],
      isStreaming: true,
    });
    expect(html).not.toContain('Thinking…');
    expect(html).toContain('shimmer-text');
  });

  it('says that a visual is being drawn, also right after reasoning', () => {
    const html = render({
      thought: 'A chart fits best.',
      isStreaming: true,
      drawingVisual: true,
    });
    expect(html).toContain('Drawing a visual…');
    expect(html.match(/shimmer-text/g)).toHaveLength(1);
  });

  it('says so too while the model writes a Mermaid diagram', () => {
    const message = 'The way:\n\n```mermaid\nflowchart TD\n  A --> B';
    expect(render({ message, isStreaming: true })).toContain(
      'Drawing a visual…',
    );
    expect(
      render({ message: `${message}\n\`\`\`\n`, isStreaming: true }),
    ).toContain('Generating…');
  });

  it('says it is generating once answer text has started', () => {
    const html = render({
      message: 'the answer',
      thought: 'reasoning here',
      toolCalls: [search()],
      segments: thoughtThenCall,
      isStreaming: true,
    });
    expect(html).toContain('Generating…');
  });

  it('stays quiet when the answer is no longer streaming', () => {
    const html = render({
      thought: 'reasoning here',
      toolCalls: [search()],
      segments: thoughtThenCall,
    });
    expect(html).not.toContain('Thinking…');
  });

  it('defers to a run that already shows its own progress', () => {
    const html = render({
      toolCalls: [search()],
      segments: [{ kind: 'tool', call_id: 'c1' }],
      isStreaming: true,
      suppressStatusLine: true,
    });
    expect(html).not.toContain('Thinking…');
  });

  it('treats a call handed to the client as still running', () => {
    const html = render({
      toolCalls: [search({ status: 'requires_client_execution' })],
      segments: [{ kind: 'tool', call_id: 'c1' }],
      isStreaming: true,
    });
    expect(html).not.toContain('Thinking…');
    expect(html).toContain('Searching the web');
  });
});

describe('AnswerFlow step groups', () => {
  const todo = (id: string, overrides: Partial<ToolCallsType> = {}) =>
    search({
      call_id: id,
      tool_name: 'todo_list',
      action_name: 'todo_create',
      arguments: { title: `Task ${id}` },
      ...overrides,
    });
  const calls = [
    todo('a'),
    todo('b', {
      tool_name: 'cryptoprice',
      action_name: 'cryptoprice_get',
      arguments: { symbol: 'BTC', currency: 'EUR' },
      status: 'error',
    }),
    todo('c'),
  ];
  const run: AnswerSegment[] = [
    { kind: 'text', text: 'Now step 2:' },
    { kind: 'tool', call_id: 'a' },
    { kind: 'text', text: 'The price API returned 401, trying again:' },
    { kind: 'tool', call_id: 'b' },
    { kind: 'tool', call_id: 'c' },
    { kind: 'text', text: 'All done.' },
  ];
  const message =
    'Now step 2:The price API returned 401, trying again:All done.';

  it('folds three steps into one closed row with the failure count', () => {
    const html = render({ message, toolCalls: calls, segments: run });
    // The Sources row's shape: the label, then the count in its own span.
    expect(html).toMatch(/>Tools<\/span><span[^>]*>3<\/span>/);
    expect(html).toContain('1 failed');
    expect(html).toContain('aria-expanded="false"');
    // The rows stay mounted inside the closed Collapsible, inert.
    expect(html).toContain('inert');
    expect(html).toContain('Added todo “Task a”');
    expect(html).toContain('Checked the BTC price in EUR');
  });

  it('keeps the answer text where it was written around the group', () => {
    const html = render({ message, toolCalls: calls, segments: run });
    expect(html.indexOf('Now step 2:')).toBeLessThan(html.indexOf('>Tools<'));
    expect(html.indexOf('>Tools<')).toBeLessThan(html.indexOf('All done.'));
    // Narration between calls sits in the group, not in an answer bubble.
    expect(html.split('slide-in-from-bottom-1.5').length - 1).toBe(2);
    expect(html).toContain('The price API returned 401, trying again:');
  });

  it('opens a live window while the group is the end of a streaming answer', () => {
    const live = render({
      message: 'Now step 2:The price API returned 401, trying again:',
      toolCalls: [...calls.slice(0, 2), todo('c', { status: 'pending' })],
      segments: run.slice(0, 5),
      isStreaming: true,
    });
    expect(live).toContain('aria-expanded="true"');
    expect(live).toContain('h-21');
    expect(live).toContain('Adding todo “Task c”…');

    const settled = render({
      message,
      toolCalls: calls,
      segments: run,
      isStreaming: true,
    });
    expect(settled).not.toContain('h-21');
    expect(settled).toContain('aria-expanded="false"');
  });

  it('uses a meaningful line of the failed result in the group hint', async () => {
    vi.useFakeTimers();
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      const failed = todo('b', {
        status: 'error',
        result: { status_code: 401, message: 'Unauthorized' },
      });
      await act(async () => {
        root.render(
          <I18nextProvider i18n={testI18n}>
            <AnswerFlow
              toolCalls={[todo('a'), failed, todo('c')]}
              renderApproval={() => null}
              renderWikiWrite={() => null}
            />
          </I18nextProvider>,
        );
      });
      const header = container.querySelector('button[aria-expanded]')!;
      const mark = header.querySelector('[data-slot="status-mark"]')!;
      await act(async () => {
        mark.dispatchEvent(
          new PointerEvent('pointermove', {
            bubbles: true,
            pointerType: 'mouse',
          }),
        );
        vi.advanceTimersByTime(800);
      });
      expect(
        document.body.querySelector('[data-slot="tooltip-content"]')
          ?.textContent,
      ).toContain('401');
    } finally {
      await act(async () => root.unmount());
      container.remove();
      vi.useRealTimers();
    }
  });

  it('shows the result of a call that failed in-band', () => {
    const html = render({
      toolCalls: [todo('b', { status: 'error', result: { status_code: 401 } })],
      segments: [{ kind: 'tool', call_id: 'b' }],
    });
    expect(html).toContain('failed');
  });
});

describe('AnswerFlow, clarifying questions', () => {
  const ask = (overrides: Partial<ToolCallsType> = {}): ToolCallsType => ({
    tool_name: 'ask_user',
    action_name: 'ask_user',
    call_id: 'ask-1',
    arguments: {},
    status: 'awaiting_answer',
    message: 'Two things change what goes in it:',
    questions: [
      {
        id: 'q1',
        text: 'Which quarter?',
        note: null,
        multi: false,
        options: [
          { id: 'a', label: 'Q3 2026' },
          { id: 'b', label: 'Q4 2026' },
        ],
      },
    ],
    ...overrides,
  });

  it('draws the paused call as its question block, not a step row', () => {
    const html = render({
      toolCalls: [ask()],
      segments: [{ kind: 'tool', call_id: 'ask-1' }],
    });
    expect(html).toContain('data-slot="question-block"');
    expect(html).toContain('Two things change what goes in it:');
    expect(html).toContain('Which quarter?');
    expect(html).not.toContain('aria-expanded');
  });

  it('hides a question round the server refused', () => {
    const html = render({
      toolCalls: [ask({ status: 'error', error_type: 'questions_not_asked' })],
      segments: [{ kind: 'tool', call_id: 'ask-1' }],
      message: 'Here it is.',
    });
    expect(html).not.toContain('question-block');
    expect(html).not.toContain('Ask');
    expect(html).toContain('Here it is.');
  });
});
