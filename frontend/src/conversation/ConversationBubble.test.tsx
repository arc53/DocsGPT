import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

import en from '../locale/en.json';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    i18n: { language: 'en' },
    t: (key: string, opts?: Record<string, unknown>) => {
      const text =
        (key
          .split('.')
          .reduce<unknown>(
            (node, part) => (node as Record<string, unknown>)?.[part],
            en,
          ) as string | undefined) ?? key;
      return typeof text === 'string'
        ? text.replace(/{{(\w+)}}/g, (m, k) =>
            opts && k in opts ? String(opts[k]) : m,
          )
        : text;
    },
  }),
}));

const runArtifactsMock = vi.fn(
  (): {
    items: unknown[];
    failed: boolean;
    retry: () => void;
  } => ({ items: [], failed: false, retry: () => {} }),
);
vi.mock('./useRunArtifacts', () => ({
  useRunArtifacts: () => runArtifactsMock(),
}));

vi.mock('./VisualView', () => ({ default: () => <div>VISUAL</div> }));

const getVisual = vi.hoisted(() => vi.fn());
vi.mock('../api/services/conversationService', () => ({
  default: { getVisual },
}));
const copied = vi.hoisted(() => vi.fn(() => true));
vi.mock('copy-to-clipboard', () => ({ default: copied }));

import { useState } from 'react';

import { cardsFromRunArtifacts, type ArtifactCardItem } from './artifactCards';
import { ChatCompanionContext } from './chatCompanion';
import ConversationBubble from './ConversationBubble';
import ConversationMessages from './ConversationMessages';
import conversationReducer, {
  resumeQuestion,
  setConversation,
  setToolDecision,
} from './conversationSlice';
import { ToolCallsType } from './types';
import { useChatCompanionSlot } from './useChatCompanionSlot';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

// Mirrors the mocked t(): the English copy, or the key while it is unmerged.
const tr = (key: string): string =>
  (key
    .split('.')
    .reduce<unknown>(
      (node, part) => (node as Record<string, unknown>)?.[part],
      en,
    ) as string | undefined) ?? key;

const makeStore = () =>
  configureStore({
    reducer: {
      preference: () => ({
        selectedDocs: [],
        token: null,
        ttsAvailable: false,
      }),
    },
  });

const pendingCall: ToolCallsType = {
  tool_name: 'crm',
  action_name: 'crm_update',
  call_id: 'call-1',
  arguments: { id: 7 },
  status: 'awaiting_approval',
};

describe('ConversationBubble', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (ui: React.ReactElement) => {
    await act(async () => {
      root.render(<Provider store={makeStore()}>{ui}</Provider>);
    });
  };

  const buttonByText = (text: string) =>
    Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === text,
    ) as HTMLButtonElement;

  it('shows the exact local deadline for an approval and omits missing dates', async () => {
    const expires_at = '2027-03-11T14:32:00Z';
    const localTime = new Intl.DateTimeFormat('en', {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: 'numeric',
      minute: '2-digit',
      timeZoneName: 'short',
    }).format(new Date(expires_at));
    await render(
      <ConversationBubble
        type="ANSWER"
        toolCalls={[
          { ...pendingCall, expires_at },
          { ...pendingCall, call_id: 'legacy' },
        ]}
        onToolAction={() => {}}
      />,
    );
    expect(container.querySelectorAll('time')).toHaveLength(1);
    expect(container.querySelector('time')?.dateTime).toBe(expires_at);
    expect(container.textContent).toContain(`Answer by ${localTime}`);
  });

  it('shows the fixed values a call will send, not what the model asked', async () => {
    await render(
      <ConversationBubble
        type="ANSWER"
        toolCalls={[
          {
            ...pendingCall,
            arguments: { text: 'hi', chat_id: '666' },
            sent_arguments: { text: 'hi', chat_id: '111' },
          },
        ]}
        onToolAction={() => {}}
      />,
    );
    expect(container.textContent).toContain('"chat_id":"111"');
    expect(container.textContent).not.toContain('666');
    const details = container.querySelector(
      `button[aria-label="${tr('conversation.toolApproval.details')}"]`,
    ) as HTMLButtonElement;
    await act(async () => details.click());
    expect(container.querySelector('pre')?.textContent).toContain('"111"');
    expect(container.textContent).not.toContain('666');
  });

  it('renders the approval bar on Button variants and disables Approve while a deny reason is typed', async () => {
    await render(
      <ConversationBubble
        type="ANSWER"
        toolCalls={[pendingCall]}
        onToolAction={() => {}}
      />,
    );

    const approve = buttonByText(tr('conversation.toolApproval.approve'));
    const deny = buttonByText(tr('conversation.toolApproval.deny'));
    expect(approve.dataset.variant).toBe('default');
    expect(approve.dataset.size).toBe('sm');
    expect(approve.dataset.shape).toBe('pill');
    expect(approve.disabled).toBe(false);
    expect(deny.dataset.variant).toBe('ghost');
    expect(deny.dataset.size).toBe('sm');

    const details = container.querySelector(
      `button[aria-label="${tr('conversation.toolApproval.details')}"]`,
    ) as HTMLButtonElement;
    expect(details.dataset.variant).toBe('ghost-muted');
    expect(details.dataset.size).toBe('icon-sm');
    expect(details.hasAttribute('title')).toBe(false);
    expect(details.getAttribute('aria-expanded')).toBe('false');

    await act(async () => deny.click());
    const input = container.querySelector('input') as HTMLInputElement;
    expect(input.dataset.size).toBe('sm');
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!;
      setter.call(input, 'wrong record');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });

    expect(buttonByText(tr('conversation.toolApproval.approve')).disabled).toBe(
      true,
    );
    expect(
      buttonByText(tr('conversation.toolApproval.deny')).dataset.variant,
    ).toBe('ghost');
  });

  // L9: the arguments block sits on the muted approval card, so it is a
  // subtle Card (bordered well on the page background) around the recipe.
  it('shows the approval arguments in a subtle Card with the mono recipe', async () => {
    await render(
      <ConversationBubble
        type="ANSWER"
        toolCalls={[pendingCall]}
        onToolAction={() => {}}
      />,
    );
    const details = container.querySelector(
      `button[aria-label="${tr('conversation.toolApproval.details')}"]`,
    ) as HTMLButtonElement;
    await act(async () => details.click());
    const pre = container.querySelector('pre')!;
    expect(pre.textContent).toContain('"id": 7');
    expect(pre.className.split(' ')).toEqual(
      expect.arrayContaining([
        'font-mono',
        'text-xs',
        'whitespace-pre-wrap',
        'wrap-break-word',
      ]),
    );
    // The scroll cap sits on an inner scroller inside the Card's padding,
    // so the scrollbar stays clear of the rounded corners.
    const scroller = pre.parentElement!;
    expect(scroller.className.split(' ')).toEqual(
      expect.arrayContaining([
        'scrollbar-overlay',
        'overflow-y-auto',
        'max-h-40',
      ]),
    );
    // ui/code-block CodeBlock surface="subtle" maxHeight="sm".
    expect(pre.dataset.slot).toBe('code-block');
    const card = scroller.parentElement!;
    expect(card.getAttribute('data-slot')).toBe('card');
    expect(card.getAttribute('data-variant')).toBe('subtle');
    expect(card.getAttribute('data-padding')).toBe('sm');
  });

  it('folds an answer past four artifacts into one that opens its list', async () => {
    const openArtifactList = vi.fn();
    const files = ['a.pdf', 'b.xlsx', 'c.docx', 'd.png', 'e.csv'];
    await render(
      <ChatCompanionContext.Provider
        value={{ openSources: () => {}, openArtifactList }}
      >
        <ConversationBubble
          type="ANSWER"
          message="Done."
          onOpenArtifact={() => {}}
          toolCalls={[
            {
              tool_name: 'code_executor',
              action_name: 'run_code',
              call_id: 'c1',
              arguments: {},
              status: 'completed',
              artifacts: files.map((f, i) => ({ id: `id-${i}`, filename: f })),
            } as ToolCallsType,
          ]}
        />
      </ChatCompanionContext.Provider>,
    );
    const cards = container.querySelectorAll('[data-slot="artifact-card"]');
    expect(cards).toHaveLength(4);
    await act(async () =>
      (
        cards[3].querySelector('[data-artifact-open]') as HTMLButtonElement
      ).click(),
    );
    expect(openArtifactList).toHaveBeenCalledOnce();
    expect(openArtifactList.mock.calls[0][0]).toHaveLength(5);
  });

  const fileCall = (files: string[]): ToolCallsType =>
    ({
      tool_name: 'code_executor',
      action_name: 'run_code',
      call_id: 'c1',
      arguments: {},
      status: 'completed',
      artifacts: files.map((f, i) => ({ id: `id-${i}`, filename: f })),
    }) as ToolCallsType;

  // Two answers can lead with the same artifact (an edit keeps its id); only
  // the one whose list is open is marked, and its list follows its files.
  it('marks and updates only the answer whose list is open', async () => {
    const syncArtifactList = vi.fn();
    const five = ['a.pdf', 'b.xlsx', 'c.docx', 'd.png', 'e.csv'];
    let addFile: () => void = () => {};
    let openKey: string | null = null;
    function Harness() {
      const [owner, setOwner] = useState<string | null>(null);
      const [files, setFiles] = useState(five);
      addFile = () => setFiles([...five, 'f.json']);
      openKey = owner;
      return (
        <ChatCompanionContext.Provider
          value={{
            openArtifactList: (_items: ArtifactCardItem[], key: string) =>
              setOwner(key),
            openArtifactListKey: owner,
            syncArtifactList,
          }}
        >
          <ConversationBubble
            type="ANSWER"
            message="First"
            onOpenArtifact={() => {}}
            toolCalls={[fileCall(files)]}
          />
          <ConversationBubble
            type="ANSWER"
            message="Second"
            onOpenArtifact={() => {}}
            toolCalls={[fileCall(five)]}
          />
        </ChatCompanionContext.Provider>
      );
    }
    await render(<Harness />);
    // Each answer's fourth card is its “N more files”.
    const moreButtons = () =>
      Array.from(container.querySelectorAll('ul')).map(
        (list) =>
          list.querySelectorAll<HTMLButtonElement>('[data-artifact-open]')[3],
      );
    expect(moreButtons()).toHaveLength(2);
    await act(async () => moreButtons()[0].click());
    expect(
      moreButtons().map((b) => b.getAttribute('aria-current') === 'true'),
    ).toEqual([true, false]);

    syncArtifactList.mockClear();
    await act(async () => addFile());
    const synced = syncArtifactList.mock.calls.filter(
      ([key]) => key === openKey,
    );
    expect(synced.at(-1)![1]).toHaveLength(6);
  });

  // The builder preview's companion opens artifacts only.
  it('keeps sources in their own panel when the companion has no sources slot', async () => {
    const sources = [1, 2].map((n) => ({
      title: `Doc ${n}`,
      text: `Excerpt ${n}`,
      source: `doc-${n}.pdf`,
    }));
    await render(
      <ChatCompanionContext.Provider value={{ openArtifactList: () => {} }}>
        <ConversationBubble type="ANSWER" message="Answer" sources={sources} />
      </ChatCompanionContext.Provider>,
    );
    const header = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        'button[data-variant="ghost"]',
      ),
    ).find((b) => b.textContent?.includes(tr('conversation.sources.title')))!;
    expect(header.getAttribute('aria-haspopup')).toBe('dialog');
    await act(async () => header.click());
    expect(document.body.querySelector('[role="dialog"]')).not.toBeNull();
  });

  // An artifact-only run: nothing to show until it has a file.
  it('renders nothing for a finished run with no answer and no files', async () => {
    await render(
      <ConversationBubble
        type="ANSWER"
        workflowRunId="run-1"
        onOpenArtifact={() => {}}
      />,
    );
    expect(container.innerHTML).toBe('');
  });

  // A run that failed before it wrote anything still shows its steps.
  it('shows a run with no answer when it has steps', async () => {
    await render(
      <ConversationBubble
        type="ANSWER"
        workflowRunId="run-1"
        workflow={{
          steps: [
            {
              nodeId: 'b',
              nodeType: 'state',
              title: 'Compute budget',
              status: 'failed',
              error: 'division by zero',
            },
          ],
        }}
        onOpenArtifact={() => {}}
      />,
    );
    expect(
      container.querySelector('button[aria-expanded]')?.textContent,
    ).toContain(tr('conversation.workflow.title'));
  });

  it('shows a run with no answer once it has files', async () => {
    runArtifactsMock.mockReturnValueOnce({
      items: [
        {
          id: 'r1',
          title: 'QBR',
          kind: 'pdf',
          version: 1,
          filename: 'qbr.pdf',
          toolName: '',
          downloadable: true,
        },
      ],
      failed: false,
      retry: () => {},
    });
    await render(
      <ConversationBubble
        type="ANSWER"
        workflowRunId="run-1"
        onOpenArtifact={() => {}}
      />,
    );
    expect(
      container.querySelectorAll('[data-slot="artifact-card"]'),
    ).toHaveLength(1);
  });

  it('opens a workflow file at the same version from its link and card', async () => {
    runArtifactsMock.mockReturnValueOnce({
      items: [
        {
          id: 'run-file',
          filename: 'sales.xlsx',
          title: 'Sales',
          kind: 'spreadsheet',
          version: 3,
          toolName: '',
          downloadable: true,
        },
      ],
      failed: false,
      retry: () => {},
    });
    const onOpenArtifact = vi.fn();
    await render(
      <ConversationBubble
        type="ANSWER"
        message="[View sales](sandbox:/mnt/data/sales.xlsx)"
        workflowRunId="run-1"
        onOpenArtifact={onOpenArtifact}
      />,
    );
    await act(async () => buttonByText('View sales').click());
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-artifact-open]')!
        .click(),
    );
    const request = {
      id: 'run-file',
      toolName: '',
      kind: 'spreadsheet',
      version: 3,
    };
    expect(onOpenArtifact.mock.calls).toEqual([[request], [request]]);
  });

  const earlier = '2026-05-01T11:00:00Z';
  const later = '2026-05-01T12:00:00Z';
  it.each([
    ['a later edit', later, earlier, earlier, 'first'],
    ['tied writes', earlier, earlier, earlier, 'second'],
    ['a missing update time', earlier, later, null, 'second'],
    ['missing dates', undefined, undefined, undefined, 'second'],
  ])(
    'matches workflow filenames by last write with %s and keeps card order',
    async (_, firstUpdated, secondCreated, secondUpdated, target) => {
      const file = { kind: 'document', filename: 'sales.xlsx', title: null };
      const items = cardsFromRunArtifacts([
        { ...file, id: 'first', current_version: 2, updated_at: firstUpdated },
        {
          ...file,
          id: 'second',
          current_version: 1,
          created_at: secondCreated,
          updated_at: secondUpdated,
        },
      ]);
      runArtifactsMock.mockReturnValueOnce({
        items,
        failed: false,
        retry: () => {},
      });
      const onOpenArtifact = vi.fn();
      await render(
        <ConversationBubble
          type="ANSWER"
          message="[Latest](sandbox:/mnt/data/sales.xlsx) [Explicit](sandbox:/artifacts/second)"
          workflowRunId="run-1"
          onOpenArtifact={onOpenArtifact}
        />,
      );
      const cards = container.querySelectorAll<HTMLButtonElement>(
        '[data-artifact-open]',
      );
      await act(async () => {
        buttonByText('Latest').click();
        buttonByText('Explicit').click();
        cards[0].click();
        cards[1].click();
      });
      expect(
        onOpenArtifact.mock.calls.map(([file]) => [file.id, file.version]),
      ).toEqual([
        [target, target === 'first' ? 2 : 1],
        ['second', 1],
        ['first', 2],
        ['second', 1],
      ]);
    },
  );

  const save = (id: string, ref: string, version: number): ToolCallsType => ({
    tool_name: 'code_executor',
    action_name: 'run_code',
    call_id: `${id}-${version}`,
    arguments: {},
    status: 'completed',
    artifacts: [{ id, ref, version, filename: 'chart.png' }],
  });

  it('opens the last write of a repeated filename while keeping explicit refs distinct', async () => {
    const onOpenArtifact = vi.fn();
    await render(
      <ConversationBubble
        type="ANSWER"
        message="![Latest](sandbox:/mnt/data/chart.png) [Other](artifact:A2) [Edited](artifact:A1)"
        toolCalls={[
          save('first', 'A1', 1),
          save('other', 'A2', 1),
          save('first', 'A1', 2),
        ]}
        onOpenArtifact={onOpenArtifact}
      />,
    );
    const cards = container.querySelectorAll<HTMLButtonElement>(
      '[data-artifact-open]',
    );
    expect(cards).toHaveLength(2);
    await act(async () => {
      buttonByText('Latest').click();
      buttonByText('Other').click();
      buttonByText('Edited').click();
      cards[0].click();
      cards[1].click();
    });
    const first = {
      id: 'first',
      version: 2,
      toolName: 'code_executor',
      kind: 'image',
    };
    const other = { ...first, id: 'other', version: 1 };
    expect(onOpenArtifact.mock.calls).toEqual([
      [first],
      [other],
      [first],
      [first],
      [other],
    ]);
  });

  it('marks only the matching version open when following links in a shared agent chat', async () => {
    const write = (version: number) => ({
      prompt: 'Save',
      response: `[Save ${version}](artifact:A1)`,
      tool_calls: [save('chart', 'A1', version)],
    });
    const queries = [
      write(1),
      { prompt: 'Show it', response: '[Original](artifact:A1)' },
      write(2),
      {
        prompt: 'Explain',
        response: '[Revision](sandbox:/artifact/chart)',
        error: 'Stopped.',
        errorCode: 'time_limit',
      },
      write(3),
    ];
    function Chat() {
      const slot = useChatCompanionSlot(1);
      return (
        <ChatCompanionContext.Provider value={slot.context}>
          <ConversationMessages
            queries={queries}
            status="idle"
            handleQuestion={() => {}}
            handleQuestionSubmission={() => {}}
            onOpenArtifact={slot.openArtifact}
          />
        </ChatCompanionContext.Provider>
      );
    }
    await render(<Chat />);
    const cards = container.querySelectorAll('[data-artifact-open]');
    expect(cards).toHaveLength(3);
    for (const [link, index] of [
      ['Original', 0],
      ['Revision', 1],
      ['Save 3', 2],
    ] as const) {
      await act(async () => buttonByText(link).click());
      const open = container.querySelectorAll(
        '[data-artifact-open][aria-current]',
      );
      expect(open).toHaveLength(1);
      expect(open[0]).toBe(cards[index]);
    }
  });

  it("renders a finished job's files under the reply that reports it", async () => {
    const onOpenArtifact = vi.fn();
    await render(
      <ConversationBubble
        type="ANSWER"
        message="Your chart is ready."
        onOpenArtifact={onOpenArtifact}
        jobArtifacts={[
          {
            id: 'chart',
            filename: 'chart.png',
            ref: 'A1',
            tool_name: 'code_executor',
            job_id: 'j1',
          },
        ]}
      />,
    );
    const cards = container.querySelectorAll('[data-slot="artifact-card"]');
    expect(cards.length).toBe(1);
    expect(cards[0].textContent).toContain('chart.png');
    const open = cards[0].querySelector(
      '[data-artifact-open]',
    ) as HTMLButtonElement;
    await act(async () => open.click());
    expect(onOpenArtifact).toHaveBeenCalledWith({
      id: 'chart',
      toolName: 'code_executor',
      version: undefined,
      kind: 'image',
    });
  });

  it('renders artifacts as cards under the answer and feedback as muted icon buttons', async () => {
    const onOpenArtifact = vi.fn();
    await render(
      <ChatCompanionContext.Provider
        value={{
          openSources: () => {},
          openArtifact: { id: 'art-1', version: 2 },
        }}
      >
        <ConversationBubble
          type="ANSWER"
          message="Done."
          feedback="LIKE"
          handleFeedback={() => {}}
          onOpenArtifact={onOpenArtifact}
          toolCalls={[
            {
              tool_name: 'code_executor',
              action_name: 'code_executor_run',
              call_id: 'call-2',
              arguments: {},
              status: 'completed',
              artifact_id: 'art-1',
              artifacts: [
                { id: 'art-1', filename: 'claims.csv', ref: 'A1', version: 2 },
              ],
            } as ToolCallsType,
          ]}
        />
      </ChatCompanionContext.Provider>,
    );

    const cards = container.querySelectorAll('[data-slot="artifact-card"]');
    expect(cards.length).toBe(1);
    expect(cards[0].textContent).toContain('claims.csv');
    // The card the docked panel shows is marked open.
    expect(cards[0].className).toContain('bg-secondary');
    const open = cards[0].querySelector(
      '[data-artifact-open]',
    ) as HTMLButtonElement;
    await act(async () => open.click());
    // It opens the version the card names.
    expect(onOpenArtifact).toHaveBeenCalledWith({
      id: 'art-1',
      toolName: 'code_executor',
      version: 2,
      kind: 'data',
    });
    // The action row holds only the answer's own actions now.
    expect(
      container.querySelector('[data-variant="secondary"][data-shape="pill"]'),
    ).toBeNull();

    const like = container.querySelector(
      `button[aria-label="${tr('conversation.feedback.removeLike')}"]`,
    ) as HTMLButtonElement;
    expect(like.dataset.variant).toBe('ghost-muted');
    expect(like.dataset.size).toBe('icon-sm');
    expect(like.dataset.shape).toBe('pill');

    // Every icon button in the row under the answer is a 32px muted pill
    // with a tooltip trigger and no native title.
    const copy = container.querySelector(
      `button[aria-label="${en.conversation.copy}"]`,
    ) as HTMLButtonElement;
    const dislike = container.querySelector(
      `button[aria-label="${tr('conversation.feedback.dislike')}"]`,
    ) as HTMLButtonElement;
    for (const btn of [copy, like, dislike]) {
      expect(btn.dataset.variant).toBe('ghost-muted');
      expect(btn.dataset.size).toBe('icon-sm');
      expect(btn.dataset.shape).toBe('pill');
      expect(btn.hasAttribute('title')).toBe(false);
      expect(btn.dataset.state).toBe('closed');
    }
  });

  // An empty row's margins while streaming made the end of the stream a net
  // shrink (the status line out, the buttons in), which jolts the chat scroll.
  it('draws the action row only once the answer has finished streaming', async () => {
    await render(
      <ConversationBubble type="ANSWER" message="Partial" isStreaming />,
    );
    expect(container.querySelector('.my-2.ml-4')).toBeNull();

    await render(<ConversationBubble type="ANSWER" message="Partial" />);
    const copy = container.querySelector(
      `button[aria-label="${en.conversation.copy}"]`,
    );
    expect(copy?.closest('.my-2.ml-4')).not.toBeNull();
  });

  it('lets an answer that is only a visual be copied and rated', async () => {
    const drawn: ToolCallsType = {
      tool_name: 'show_visual',
      action_name: 'show_visual',
      call_id: 'v',
      arguments: { title: 'Fees' },
      status: 'completed',
      visual: { id: 'v1', title: 'Fees' },
    };
    await render(
      <ConversationBubble
        type="ANSWER"
        message=""
        toolCalls={[drawn]}
        handleFeedback={() => {}}
      />,
    );
    const names = [...container.querySelectorAll('button')].map((button) =>
      button.getAttribute('aria-label'),
    );
    expect(names).toEqual([
      tr('conversation.copy'),
      tr('conversation.feedback.like'),
      tr('conversation.feedback.dislike'),
    ]);

    getVisual.mockResolvedValue({
      ok: true,
      json: async () => ({
        visual: {
          mode: 'on',
          html: '',
          blocks: [{ kind: 'text', text: 'Paid' }],
        },
      }),
    });
    vi.stubGlobal('ClipboardItem', undefined);
    await act(async () => container.querySelector('button')?.click());
    vi.unstubAllGlobals();
    expect(getVisual).toHaveBeenCalledWith('v1', null, undefined);
    expect(copied).toHaveBeenCalledWith('Paid');
  });

  it('renders the question edit actions as pill buttons', async () => {
    await render(<ConversationBubble type="QUESTION" message="Hello" />);

    const edit = container.querySelector(
      `button[aria-label="${tr('conversation.edit.label')}"]`,
    ) as HTMLButtonElement;
    const copy = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Copy"]',
    )!;
    for (const action of [edit, copy]) {
      expect(action.dataset.size).toBe('icon-sm');
      expect(action.dataset.variant).toBe('ghost-muted');
      expect(action.dataset.shape).toBe('pill');
    }
    // Hidden by opacity, not visibility: Tab reaches it, focus and touch show it.
    // The classes sit on its wrapper (IconButton owns its effects).
    const reveal = edit.parentElement as HTMLElement;
    expect(edit.classList.contains('invisible')).toBe(false);
    expect(reveal.classList.contains('invisible')).toBe(false);
    expect(reveal.classList.contains('opacity-0')).toBe(true);
    expect(reveal.classList.contains('group-focus-within:opacity-100')).toBe(
      true,
    );
    expect(reveal.classList.contains('pointer-coarse:opacity-100')).toBe(true);
    await act(async () => edit.click());

    const cancel = buttonByText(en.conversation.edit.cancel);
    const update = buttonByText(en.conversation.edit.update);
    expect(cancel.dataset.variant).toBe('ghost');
    expect(cancel.dataset.shape).toBe('pill');
    expect(update.dataset.variant).toBe('default');
    expect(update.dataset.shape).toBe('pill');
    expect(update.disabled).toBe(true);
  });

  it('closes an open editor once the question may no longer be edited', async () => {
    const submit = vi.fn();
    await render(
      <ConversationBubble
        type="QUESTION"
        message="Hello"
        handleUpdatedQuestionSubmission={submit}
      />,
    );
    const edit = container.querySelector(
      `button[aria-label="${tr('conversation.edit.label')}"]`,
    ) as HTMLButtonElement;
    await act(async () => edit.click());
    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    expect(textarea).not.toBeNull();

    // An answer starts: the question is locked while the editor is open.
    await render(
      <ConversationBubble
        type="QUESTION"
        message="Hello"
        canEdit={false}
        handleUpdatedQuestionSubmission={submit}
      />,
    );
    expect(container.querySelector('textarea')).toBeNull();
    expect(buttonByText(en.conversation.edit.update)).toBeUndefined();
    expect(submit).not.toHaveBeenCalled();
  });

  it('renders the question on the secondary tint with a muted row chevron', async () => {
    const scrollHeight = vi
      .spyOn(HTMLElement.prototype, 'scrollHeight', 'get')
      .mockReturnValue(200);
    await render(<ConversationBubble type="QUESTION" message="Hello" />);
    scrollHeight.mockRestore();

    const bubble = Array.from(
      container.querySelectorAll<HTMLElement>('div'),
    ).find((el) => el.className.includes('rounded-3xl'))!;
    expect(bubble.className).toContain('bg-secondary');
    expect(bubble.className).toContain('text-foreground');
    expect(bubble.className).not.toMatch(/bg-primary|text-primary-foreground/);

    const toggle = bubble.querySelector<HTMLButtonElement>(
      `button[aria-label="${tr('conversation.question.expand')}"]`,
    )!;
    expect(toggle.dataset.variant).toBe('ghost-muted');
    expect(toggle.dataset.size).toBe('icon-sm');
    expect(toggle.dataset.shape).toBe('pill');
    expect(toggle.className).not.toContain('white/20');
    expect(toggle.querySelector('img')).toBeNull();
    expect(toggle.querySelector('svg')).not.toBeNull();
  });
  describe('several approvals in one turn', () => {
    const calls: ToolCallsType[] = [
      { ...pendingCall, call_id: 'p1' },
      { ...pendingCall, call_id: 'p2' },
    ];
    const chatStore = () => {
      const store = configureStore({
        reducer: {
          conversation: conversationReducer,
          preference: () => ({
            chunks: '2',
            selectedDocs: [],
            token: null,
            ttsAvailable: false,
          }),
        },
      });
      store.dispatch(setConversation([{ prompt: 'q', tool_calls: calls }]));
      return store;
    };
    const renderTurn = async (store: ReturnType<typeof chatStore>) => {
      await act(async () => {
        root.render(
          <Provider store={store}>
            <ConversationBubble
              type="ANSWER"
              toolCalls={store.getState().conversation.queries[0].tool_calls}
              onToolAction={() => {}}
            />
          </Provider>,
        );
      });
    };

    it('offers Approve all with the number of undecided calls', async () => {
      await renderTurn(chatStore());
      const approveAll = Array.from(
        container.querySelectorAll('button'),
      ).filter(
        (b) =>
          b.textContent?.trim() ===
          tr('conversation.toolApproval.approveAll').replace(
            '{{formatted}}',
            '2',
          ),
      );
      expect(approveAll).toHaveLength(1);
    });

    it('shows a held answer with Undo while an approval is still open', async () => {
      const store = chatStore();
      store.dispatch(
        setConversation([
          {
            prompt: 'q',
            tool_calls: [
              ...calls,
              {
                tool_name: 'ask_user',
                action_name: 'ask_user',
                call_id: 'ask',
                arguments: {},
                questions: [{ text: 'Which quarter?' }],
                status: 'awaiting_answer',
              },
            ],
          },
        ]),
      );
      await store.dispatch(
        resumeQuestion({ callId: 'ask', action: { answer: 'Q3' } }),
      );
      await renderTurn(store);
      expect(container.textContent).toContain('Q3');
      expect(container.textContent).toContain(
        tr('conversation.toolApproval.waitingForOthers'),
      );
      expect(container.textContent).toContain(
        tr('conversation.toolApproval.approveAll').replace(
          '{{formatted}}',
          '2',
        ),
      );
      await act(async () =>
        buttonByText(tr('conversation.toolApproval.undo')).click(),
      );
      expect(
        store.getState().conversation.queries[0].tool_calls?.[2].local_decision,
      ).toBeUndefined();
    });

    it('offers no Undo once the decisions are sent', async () => {
      const store = chatStore();
      store.dispatch(
        setToolDecision({
          callId: 'p1',
          decision: { decision: 'approved', sent: true },
        }),
      );
      await renderTurn(store);

      expect(container.textContent).toContain(
        tr('conversation.toolApproval.state.approved'),
      );
      expect(buttonByText(tr('conversation.toolApproval.undo'))).toBeFalsy();
    });

    it('shows a held decision with Undo, and Undo asks again', async () => {
      const store = chatStore();
      store.dispatch(
        setToolDecision({ callId: 'p1', decision: { decision: 'approved' } }),
      );
      await renderTurn(store);

      expect(container.textContent).toContain(
        tr('conversation.toolApproval.state.approved'),
      );
      expect(container.textContent).toContain(
        tr('conversation.toolApproval.waitingForOthers'),
      );
      // The other card has one undecided call left: no Approve all.
      expect(
        Array.from(container.querySelectorAll('button')).some((b) =>
          b.textContent?.startsWith('Approve all'),
        ),
      ).toBe(false);

      await act(async () => {
        buttonByText(tr('conversation.toolApproval.undo')).click();
      });
      expect(
        store.getState().conversation.queries[0].tool_calls?.[0].local_decision,
      ).toBeUndefined();
    });
  });

  describe('approval card', () => {
    const githubCall: ToolCallsType = {
      tool_name: 'github',
      action_name: 'create_issue',
      call_id: 'call-2',
      arguments: { owner: 'meridianfreight', repo: 'ops-portal' },
      status: 'awaiting_approval',
      connector_key: 'github',
      connector_name: 'GitHub',
      access: 'write',
    };

    it('says approving fills in a link secret, and offers no sticky approval for it', async () => {
      const deviceCall: ToolCallsType = {
        tool_name: 'remote_device',
        action_name: 'run_command',
        call_id: 'call-3',
        arguments: {
          command:
            'gh api repos/o/r/hooks -f config[secret]={{link_secret:K7QX2M}}',
        },
        status: 'awaiting_approval',
        device_id: 'dev_1',
      };
      await render(
        <ConversationBubble
          type="ANSWER"
          toolCalls={[{ ...deviceCall, secret_refs: ['K7QX2M'] }]}
          onToolAction={() => {}}
        />,
      );
      const notice = container.querySelector(
        '[data-testid="approval-secret-refs"]',
      );
      expect(notice?.textContent).toBe(
        tr('conversation.toolApproval.secretRefs').replace(
          '{{refs}}',
          'K7QX2M',
        ),
      );
      expect(
        container.querySelector(
          '[data-slot=split-button] [aria-haspopup=menu]',
        ),
      ).toBeNull();

      // Named by its monitor when the server knows it.
      await render(
        <ConversationBubble
          type="ANSWER"
          toolCalls={[
            {
              ...deviceCall,
              secret_refs: ['K7QX2M'],
              secret_ref_labels: { K7QX2M: 'Pushes to acme/app' },
            },
          ]}
          onToolAction={() => {}}
        />,
      );
      expect(
        container.querySelector('[data-testid="approval-secret-refs"]')
          ?.textContent,
      ).toBe(
        tr('conversation.toolApproval.secretRefs').replace(
          '{{refs}}',
          tr('conversation.toolApproval.secretRefLabel')
            .replace('{{label}}', 'Pushes to acme/app')
            .replace('{{ref}}', 'K7QX2M'),
        ),
      );

      await render(
        <ConversationBubble
          type="ANSWER"
          toolCalls={[deviceCall]}
          onToolAction={() => {}}
        />,
      );
      expect(
        container.querySelector('[data-testid="approval-secret-refs"]'),
      ).toBeNull();
      expect(
        container.querySelector(
          '[data-slot=split-button] [aria-haspopup=menu]',
        ),
      ).toBeTruthy();
    });

    it('names the connector and its action, not the raw tool name', async () => {
      await render(
        <ConversationBubble
          type="ANSWER"
          toolCalls={[githubCall]}
          onToolAction={() => {}}
        />,
      );
      expect(container.textContent).toContain('GitHub · Create issue');
      expect(container.textContent).toContain(
        tr('conversation.toolApproval.state.approval'),
      );
      const spans = Array.from(container.querySelectorAll('span'));
      expect(spans.some((el) => el.textContent === 'github')).toBe(false);
    });

    it('shows a dash-named MCP action', async () => {
      await render(
        <ConversationBubble
          type="ANSWER"
          toolCalls={[
            {
              ...githubCall,
              tool_name: 'mcp_tool',
              action_name: 'notion-create-pages',
              connector_key: 'mcp:notion',
              connector_name: 'Notion',
            },
          ]}
          onToolAction={() => {}}
        />,
      );
      expect(container.textContent).toContain('Notion · Create pages');
      expect(container.textContent).not.toContain('mcp_tool');
    });

    it('keeps the arguments behind Details', async () => {
      await render(
        <ConversationBubble
          type="ANSWER"
          toolCalls={[githubCall]}
          onToolAction={() => {}}
        />,
      );
      expect(container.querySelector('pre')).toBeNull();
    });

    it('fits the chat column', async () => {
      await render(
        <ConversationBubble
          type="ANSWER"
          toolCalls={[githubCall]}
          onToolAction={() => {}}
        />,
      );
      const approve = buttonByText(tr('conversation.toolApproval.approve'));
      let node: HTMLElement | null = approve;
      const chain: string[][] = [];
      while (node && node !== container) {
        chain.push(node.className.split(' '));
        node = node.parentElement;
      }
      // The card and the wrapper around it both shrink below their content.
      expect(
        chain.filter((c) => c.includes('min-w-0')).length,
      ).toBeGreaterThanOrEqual(2);
      expect(chain.some((c) => c.includes('flex-wrap'))).toBe(true);
    });
  });

  describe('source cards', () => {
    const sources = [
      {
        title: 'Guide',
        text: 'Guide text',
        source: 'https://example.com/guide',
      },
      { title: 'Notes', text: 'Notes text', source: 'local' },
    ];
    const sheet = () => document.body.querySelector('[role="dialog"]');
    const cards = () =>
      Array.from(
        container.querySelectorAll<HTMLElement>('[id^="source-"] > div'),
      );
    const cardButton = (i: number) =>
      cards()[i].querySelector<HTMLButtonElement>(':scope > button')!;

    it('opens saved web and legacy links but never infers a link from a title', async () => {
      const web = 'HTTPS://example.com/Guide';
      const legacy = 'https://example.com/Old';
      await render(
        <ConversationBubble
          type="ANSWER"
          message="See [1], [2] and [3]."
          sources={[
            { title: 'Guide', text: 'First', source: web },
            { title: 'Guide', text: 'Second', link: legacy },
            { title: web, text: 'Third', source: 'guide.md' },
          ]}
        />,
      );
      expect(
        cards().map((card) => card.querySelector('a')?.getAttribute('href')),
      ).toEqual([web, legacy, undefined]);
      expect(cards()[2].textContent).toContain(web);
      expect(cardButton(2).textContent).toBe('Third');
    });

    it("opens that card's source in the sheet when a card is clicked", async () => {
      await render(
        <ConversationBubble type="ANSWER" message="Hi" sources={sources} />,
      );
      expect(sheet()).toBeNull();
      await act(async () => cardButton(1).click());
      expect(sheet()).not.toBeNull();
      // The reader's second level: Back to the list, the source's own title.
      expect(
        sheet()!.querySelector(
          `button[aria-label="${tr('conversation.sources.reader.back')}"]`,
        ),
      ).not.toBeNull();
      expect(
        sheet()!.querySelector('h2, [data-slot="sheet-title"]')?.textContent,
      ).toBe('Notes');
    });

    it('is a native stretched button with the focus ring on the card', async () => {
      await render(
        <ConversationBubble type="ANSWER" message="Hi" sources={sources} />,
      );
      const card = cards()[0];
      expect(card.getAttribute('role')).toBeNull();
      expect(card.hasAttribute('tabindex')).toBe(false);
      expect(card.className).toContain('relative');
      expect(card.className).toContain('has-[>button:focus-visible]:ring-3');
      const button = cardButton(0);
      expect(button.type).toBe('button');
      expect(button.className).toContain('outline-none');
      expect(button.className).toContain('after:absolute');
      expect(button.className).toContain('after:inset-0');
      // A button takes phrasing content only.
      expect(button.querySelector('p, div')).toBeNull();
      expect(button.textContent).toBe('Guide text');
    });

    it('keeps the link outside the button and in tab order after it', async () => {
      await render(
        <ConversationBubble type="ANSWER" message="Hi" sources={sources} />,
      );
      const card = cards()[0];
      expect(cardButton(0).querySelector('a')).toBeNull();
      const link = card.querySelector<HTMLAnchorElement>(':scope > a')!;
      expect(link).not.toBeNull();
      expect(link.className).toContain('relative');
      expect(link.className).toContain('z-10');
      const stops = Array.from(
        container.querySelectorAll<HTMLElement>(
          '[id^="source-"] button, [id^="source-"] a',
        ),
      );
      expect(stops).toEqual([cardButton(0), link, cardButton(1)]);
    });

    it("shows a synced source's connector logo on its link row", async () => {
      await render(
        <ConversationBubble
          type="ANSWER"
          message="Hi"
          sources={[
            {
              title: 'Plan',
              text: 'Plan text',
              source: 'https://drive.google.com/file/d/1',
              connector_key: 'google_drive',
              connector_name: 'Google Drive',
            },
          ]}
        />,
      );
      const link = container.querySelector('[id^="source-"] a')!;
      expect(link.getAttribute('href')).toBe(
        'https://drive.google.com/file/d/1',
      );
      const icon = link.querySelector('svg')!;
      expect(icon.classList.contains('lucide-file-text')).toBe(false);
    });

    it('says a withheld source was left out instead of showing its placeholder', async () => {
      await render(
        <ConversationBubble
          type="ANSWER"
          message="Hi"
          sources={[
            {
              title: 'Planted.md',
              text: '[Withheld by a content policy.]...',
              source: 'local',
              withheld: 'policy',
            },
          ]}
        />,
      );
      expect(cardButton(0).textContent).toBe(
        tr('conversation.sources.withheldNote'),
      );
    });

    it('keeps the file glyph on a plain link', async () => {
      await render(
        <ConversationBubble type="ANSWER" message="Hi" sources={sources} />,
      );
      const icon = container.querySelector('[id^="source-"] a svg')!;
      expect(icon.classList.contains('lucide-file-text')).toBe(true);
    });

    it('shows no hover preview', async () => {
      await render(
        <ConversationBubble type="ANSWER" message="Hi" sources={sources} />,
      );
      await act(async () => {
        cards()[0].dispatchEvent(
          new MouseEvent('mouseover', { bubbles: true }),
        );
      });
      expect(container.querySelector('.bg-popover')).toBeNull();
      expect(container.textContent?.match(/Guide text/g)?.length).toBe(1);
    });

    it('follows the link without opening the sheet', async () => {
      await render(
        <ConversationBubble type="ANSWER" message="Hi" sources={sources} />,
      );
      const link = cards()[0].querySelector('a')!;
      link.addEventListener('click', (e) => e.preventDefault());
      await act(async () => link.click());
      expect(sheet()).toBeNull();
    });

    it('renders "more sources" as a focus-ringed button that opens the sheet', async () => {
      const many = [1, 2, 3, 4, 5].map((n) => ({
        title: `S${n}`,
        text: `Text ${n}`,
        source: 'local',
      }));
      await render(
        <ConversationBubble type="ANSWER" message="Hi" sources={many} />,
      );
      const more = Array.from(
        container.querySelectorAll<HTMLButtonElement>('button'),
      ).find((b) => b.className.includes('flex-col-reverse'))!;
      expect(more).toBeDefined();
      expect(more.type).toBe('button');
      expect(more.getAttribute('role')).toBeNull();
      expect(more.className).toContain('outline-none');
      expect(more.className).toContain('focus-visible:ring-3');
      expect(more.className).toContain('text-left');
      await act(async () => more.click());
      expect(sheet()).not.toBeNull();
    });
  });

  it('shows a failed answer as a destructive Alert with the raw error as detail', async () => {
    const raw = 'AuthenticationError: Error code: 401 - invalid_api_key';
    await render(
      <ConversationBubble
        type="ERROR"
        message={raw}
        retryBtn={<button type="button">retry</button>}
      />,
    );
    const alert = container.querySelector<HTMLElement>('[role="alert"]')!;
    expect(alert.dataset.slot).toBe('alert');
    expect(alert.dataset.variant).toBe('destructive');
    expect(alert.className).not.toContain('rounded-full');
    expect(alert.textContent).toContain(tr('conversation.failedTitle'));
    const detail = alert.querySelector('[data-slot="alert-description"]')!;
    expect(detail.textContent).toContain(raw);
    expect(detail.innerHTML).toContain('font-mono');
    // Retry sits beside a Copy button that copies the error for a report.
    const copy = container.querySelector<HTMLButtonElement>(
      `button[aria-label="${tr('conversation.copy')}"]`,
    );
    expect(copy).not.toBeNull();
    expect(buttonByText('retry')).toBeDefined();
  });

  it('shows a curated error as readable text, with its fix at the end of it', async () => {
    const curated =
      'This message and its attached files are too large for the model.';
    await render(
      <ConversationBubble
        type="ERROR"
        message={curated}
        errorCode="context_length_exceeded"
        errorAction={<button type="button">add-knowledge</button>}
        retryBtn={<button type="button">retry</button>}
      />,
    );
    const detail = container.querySelector(
      '[role="alert"] [data-slot="alert-description"]',
    )!;
    expect(detail.textContent).toContain(curated);
    expect(detail.innerHTML).not.toContain('font-mono');
    const fix = buttonByText('add-knowledge')!;
    // Not a <p>: a busy fix shows a block spinner, which a paragraph can't hold.
    expect(fix.parentElement!.tagName).toBe('DIV');
    expect(fix.parentElement!.className).toContain('leading-relaxed');
    expect(fix.parentElement!.textContent).toBe(`${curated} add-knowledge`);
    expect(detail.querySelector('p')).toBeNull();
  });

  it('says that an answer is not complete below its part, with one row of actions', async () => {
    await render(
      <ConversationBubble
        type="ANSWER"
        message="Half an ans"
        error="The model has reached its usage limit."
        errorCode="model_limit"
        errorAction={<button type="button">fix</button>}
        retryBtn={<button type="button" aria-label="retry" />}
      />,
    );
    const alert = container.querySelector<HTMLElement>('[role="alert"]')!;
    expect(alert.textContent).toBe(
      `${tr('conversation.incompleteTitle')}The model has reached its usage limit. fix`,
    );
    expect(tr('conversation.incompleteTitle')).toBe(
      "The answer isn't complete",
    );
    const text = container.textContent!;
    expect(text.indexOf('Half an ans')).toBeLessThan(
      text.indexOf(alert.textContent!),
    );
    const row = [...container.querySelectorAll('button[aria-label]')];
    expect(row.map((button) => button.getAttribute('aria-label'))).toEqual([
      'retry',
      tr('conversation.copy'),
    ]);
    expect(
      alert.compareDocumentPosition(row[0]) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Copy is the answer's: the reader wants what the model wrote.
    copied.mockClear();
    await act(async () => (row[1] as HTMLButtonElement).click());
    expect(copied).toHaveBeenCalledWith('Half an ans');
  });

  it('shows an answer the user stopped as a note, not a failure', async () => {
    const stopped = 'You stopped this answer before it wrote anything.';
    await render(
      <ConversationBubble
        type="ERROR"
        message={stopped}
        errorCode="stopped"
        retryBtn={<button type="button">retry</button>}
      />,
    );
    expect(container.querySelector('[role="alert"]')).toBeNull();
    const note = container.querySelector<HTMLElement>('[role="note"]')!;
    expect(note.dataset.variant).toBe('info');
    expect(note.textContent).toContain(tr('conversation.stoppedTitle'));
    expect(note.textContent).toContain(stopped);
    expect(buttonByText('retry')).toBeDefined();
  });

  it('says below a visual that a stopped answer is not complete, as a note', async () => {
    await render(
      <ConversationBubble
        type="ANSWER"
        toolCalls={[
          {
            call_id: 'v',
            tool_name: 'show_visual',
            action_name: 'show_visual',
            arguments: {},
            status: 'completed',
            visual: { id: 'v1', title: 'Fees' },
          },
        ]}
        error={tr('conversation.errors.stoppedPart')}
        errorCode="stopped"
      />,
    );
    const note = container.querySelector<HTMLElement>(
      '[role="note"][data-variant="info"]',
    )!;
    expect(note.textContent).toBe(
      "The answer isn't completeYou stopped this answer.",
    );
  });

  it('makes the Sources header a step row that opens the All sources sheet', async () => {
    const sources = [1, 2, 3, 4].map((n) => ({
      title: `Doc ${n}`,
      text: `Excerpt ${n}`,
      source: `doc-${n}.pdf`,
    }));
    await render(
      <ConversationBubble type="ANSWER" message="Answer" sources={sources} />,
    );
    const header = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        'button[data-variant="ghost"]',
      ),
    ).find((b) => b.textContent?.includes(tr('conversation.sources.title')))!;
    expect(header).toBeDefined();
    expect(header.dataset.size).toBe('sm');
    expect(header.textContent).toContain('4');
    expect(header.getAttribute('aria-haspopup')).toBe('dialog');
    await act(async () => header.click());
    expect(document.body.querySelector('[role="dialog"]')).not.toBeNull();
  });

  it("opens the sources in the chat's side panel slot when there is one", async () => {
    const sources = [1, 2, 3, 4].map((n) => ({
      title: `Doc ${n}`,
      text: `Excerpt ${n}`,
      source: `doc-${n}.pdf`,
    }));
    const openSources = vi.fn();
    await render(
      <ChatCompanionContext.Provider value={{ openSources }}>
        <ConversationBubble
          type="ANSWER"
          message="Answer"
          sources={sources}
          answeredAt="2026-11-30T09:00:00"
        />
      </ChatCompanionContext.Provider>,
    );
    const header = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        'button[data-variant="ghost"]',
      ),
    ).find((b) => b.textContent?.includes(tr('conversation.sources.title')))!;
    expect(header.hasAttribute('aria-haspopup')).toBe(false);
    await act(async () => header.click());
    // With when the answer was saved, for its reader.
    expect(openSources).toHaveBeenLastCalledWith(
      sources,
      undefined,
      '2026-11-30T09:00:00',
    );
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();

    // A card opens its own source's reader in the same slot.
    const card = container.querySelector<HTMLButtonElement>(
      '#source-2 > div > button',
    )!;
    await act(async () => card.click());
    expect(openSources).toHaveBeenLastCalledWith(
      sources,
      2,
      '2026-11-30T09:00:00',
    );
  });

  it('shows the slider values of a question by visual, and copies only the words', async () => {
    await render(
      <ConversationBubble
        type="QUESTION"
        message="Why?"
        sliderValues={[
          { visual: 'Late fee', label: 'Load (EUR)', value: '20,000' },
          { visual: 'Late fee', label: 'Fee', value: '€600', result: true },
          { visual: 'Late fee', label: 'Days late', value: '12' },
          { visual: 'Late fee', label: 'רווח', value: '5%', result: true },
          { visual: 'Rates', label: 'Rate', value: '5 %' },
        ]}
      />,
    );
    const values = container.querySelector('[data-slot="slider-values"]')!;
    expect(
      [...values.querySelectorAll('p')].map((line) => line.textContent),
    ).toEqual([
      'Late fee: Load (EUR) 20,000 · Days late 12 → Results: Fee €600 · רווח 5%',
      'Rates: Rate 5 %',
    ]);
    // The arrow is for the eyes, its words are for a screen reader.
    expect(values.querySelector('[aria-hidden]:not(svg)')?.textContent).toBe(
      ' → ',
    );
    expect(values.querySelector('.sr-only')?.textContent).toBe('Results: ');
    // A name from right to left turns nothing around it.
    expect(
      [...values.querySelectorAll('bdi')].map((part) => part.textContent),
    ).toContain('רווח');
    // A line breaks between two of them, not between a name and its number.
    expect(
      [...values.querySelectorAll('.inline-block')].map(
        (part) => part.textContent,
      ),
    ).toEqual([
      'Load (EUR) 20,000',
      'Days late 12',
      'Fee €600',
      'רווח 5%',
      'Rate 5 %',
    ]);
    expect(values.querySelector('button')).toBeNull();
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('button[aria-label="Copy"]')!
        .click(),
    );
    expect(copied).toHaveBeenCalledWith('Why?');
  });

  // S1: every panel under an answer shares the answer surface.
  it('puts the question attachment chip on the answer surface', async () => {
    await render(
      <ConversationBubble
        type="QUESTION"
        message="What changed?"
        filesAttached={[{ id: 'f1', fileName: 'rates.pdf' }]}
      />,
    );
    const chip = container.querySelector('[title="rates.pdf"]')!;
    expect(chip.className).toContain('bg-answer-surface');
    expect(chip.className).not.toContain('bg-muted');
  });
});
