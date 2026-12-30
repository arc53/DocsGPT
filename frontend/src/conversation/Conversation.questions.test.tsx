import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const deadline = '2099-06-01T10:11:12.123456+00:00';
const paused = {
  prompt: 'write the QBR deck',
  tool_calls: [
    {
      tool_name: 'ask_user',
      action_name: 'ask_user',
      call_id: 'ask-1',
      arguments: {},
      status: 'awaiting_answer',
      expires_at: deadline,
      message: 'Two things change what goes in it:',
      questions: [{ id: 'q1', text: 'Which quarter?', options: [] }],
    },
  ],
};
const state = {
  preference: {
    token: null,
    selectedAgent: null,
    selectedModel: { id: 'chosen' } as { id: string } | null,
    agents: [],
  },
  conversation: {
    conversationId: 'conv-1',
    queries: [paused] as unknown[],
    status: 'awaiting_tool_actions',
  },
  upload: { attachments: [] as unknown[] },
};
const dispatch = vi.fn();
vi.mock('react-redux', () => ({
  useSelector: (selector: (s: typeof state) => unknown) => selector(state),
  useDispatch: () => dispatch,
}));
vi.mock('react-router-dom', () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({ conversationId: 'conv-1' }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}));
// The composer reports what it was given and sends what the test types.
const composer = vi.hoisted(() => ({
  props: null as null | {
    onSubmit: (text: string) => void;
    placeholder?: string;
    sendBlocked?: boolean;
    confirmSend?: (send: () => void) => void;
  },
}));
vi.mock('../components/MessageInput', () => ({
  default: (props: { onSubmit: (text: string) => void }) => {
    composer.props = props;
    return null;
  },
}));
vi.mock('../components/ArtifactPanel', () => ({ default: () => null }));
vi.mock('./ArtifactsPanel', () => ({ default: () => null }));
vi.mock('./SourcesPanel', () => ({ default: () => null }));
vi.mock('../Hero', () => ({
  default: () => null,
  HeroModelSelect: () => (
    <button aria-label="conversation.selectModel">
      conversation.models.choose
    </button>
  ),
}));
vi.mock('./conversationSlice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./conversationSlice')>()),
  fetchAnswer: (arg: unknown) => ({ type: 'fetchAnswer', payload: arg }),
  loadConversation: (arg: unknown) => ({ type: 'load', payload: arg }),
  reloadAfterRejectedSkip: (id: string, question: string) => ({
    type: 'reloadAfterRejectedSkip',
    payload: { id, question },
  }),
  resumeQuestion: (arg: unknown) => ({ type: 'resumeQuestion', payload: arg }),
}));

import { composerDraftKey } from '../components/message-input/composerDraft';
import Conversation from './Conversation';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  dispatch.mockReset();
  state.preference.selectedModel = { id: 'chosen' };
  state.conversation.queries = [paused];
  state.upload.attachments = [];
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const sent = (type: string) =>
  dispatch.mock.calls.map(([action]) => action).filter((a) => a?.type === type);

describe('Conversation, a turn paused on questions', () => {
  it('answers on the saved model even without a current selection', async () => {
    state.preference.selectedModel = null;
    await act(async () => root.render(<Conversation />));
    expect(composer.props?.placeholder).toBe('questions.typeAnswer');
    expect(composer.props?.sendBlocked).toBe(false);
    await act(async () => send('  Q3, for their team '));
    expect(sent('resumeQuestion')).toEqual([
      {
        type: 'resumeQuestion',
        payload: { callId: 'ask-1', action: { answer: 'Q3, for their team' } },
      },
    ]);
    // Not a new turn: no question bubble, no new request.
    expect(sent('fetchAnswer')).toEqual([]);
    expect(
      dispatch.mock.calls.some(([a]) => a?.type === 'conversation/addQuery'),
    ).toBe(false);
  });

  const send = (value: string) => {
    const props = composer.props!;
    if (props.confirmSend) props.confirmSend(() => props.onSubmit(value));
    else props.onSubmit(value);
  };
  const button = (name: string) =>
    Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === name,
    )!;
  const approval = {
    prompt: 'schedule',
    tool_calls: [
      {
        call_id: 'a',
        tool_name: 'api',
        action_name: 'send',
        arguments: {},
        status: 'awaiting_approval',
        expires_at: deadline,
      },
    ],
  };

  const editor = () =>
    container.querySelector<HTMLTextAreaElement>(
      'textarea[aria-label="conversation.edit.placeholder"]',
    );

  const editQuestion = async (draft: string) => {
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>(
          '[aria-label="conversation.edit.label"]',
        )!
        .click(),
    );
    await act(async () => {
      const input = editor()!;
      Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        'value',
      )!.set!.call(input, draft);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };

  it('disables Retry and Edit until a model is chosen for a new run', async () => {
    state.conversation.queries = [{ prompt: 'Try again', error: 'Failed' }];
    state.preference.selectedModel = null;
    await act(async () => root.render(<Conversation />));
    const retry = container.querySelector<HTMLButtonElement>(
      '[aria-label="conversation.retry"]',
    )!;
    const edit = container.querySelector<HTMLButtonElement>(
      '[aria-label="conversation.edit.label"]',
    )!;
    expect(retry.disabled).toBe(true);
    expect(edit.disabled).toBe(true);
    expect(container.textContent).toContain('conversation.models.choose');
    state.preference.selectedModel = { id: 'replacement' };
    await act(async () => root.render(<Conversation />));
    expect(retry.disabled).toBe(false);
    expect(edit.disabled).toBe(false);
    expect(sent('fetchAnswer')).toHaveLength(0);
    await act(async () => retry.click());
    expect(sent('fetchAnswer')).toMatchObject([
      { payload: { question: 'Try again', indx: 0 } },
    ]);
  });

  it('keeps an open edit when the model disappears and a replacement is picked', async () => {
    state.conversation.queries = [{ prompt: 'Original', response: 'Done' }];
    await act(async () => root.render(<Conversation />));
    await editQuestion('Revised');
    state.preference.selectedModel = null;
    await act(async () => root.render(<Conversation />));
    expect(button('conversation.edit.update').disabled).toBe(true);
    await act(async () => {
      editor()!.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
      button('conversation.models.choose').dispatchEvent(
        new MouseEvent('mousedown', { bubbles: true }),
      );
    });
    state.preference.selectedModel = { id: 'replacement' };
    await act(async () => root.render(<Conversation />));
    expect(editor()?.value).toBe('Revised');
    expect(sent('fetchAnswer')).toHaveLength(0);
    await act(async () => button('conversation.edit.update').click());
    expect(sent('fetchAnswer')).toMatchObject([
      { payload: { question: 'Revised', indx: 0 } },
    ]);
  });

  it.each(['cancel', 'Escape', 'turn change', 'model removal'])(
    'keeps the edit draft when the skip confirmation closes on %s',
    async (dismiss) => {
      state.conversation.queries = [approval];
      await act(async () => root.render(<Conversation />));
      const draft = 'Schedule for Friday';
      await editQuestion(draft);
      await act(async () => button('conversation.edit.update').click());
      expect(document.body.textContent).toContain(
        'conversation.toolApproval.skipWarning',
      );

      if (dismiss === 'model removal') {
        state.preference.selectedModel = null;
        await act(async () => root.render(<Conversation />));
        expect(document.querySelector('[role="dialog"]')).toBeNull();
        state.preference.selectedModel = { id: 'replacement' };
        await act(async () => root.render(<Conversation />));
      } else if (dismiss === 'turn change') {
        state.conversation.queries = [{ prompt: approval.prompt }];
        await act(async () => root.render(<Conversation />));
      } else if (dismiss === 'Escape') {
        await act(async () => {
          document.dispatchEvent(
            new KeyboardEvent('keydown', { key: 'Escape' }),
          );
        });
      } else {
        const cancel = button('cancel');
        await act(async () => {
          cancel.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
          cancel.click();
        });
      }
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(sent('conversation/resendQuery')).toHaveLength(0);
      expect(sent('fetchAnswer')).toHaveLength(0);
      expect(editor()?.value).toBe(draft);

      await act(async () => button('conversation.edit.update').click());
      if (dismiss !== 'turn change') {
        await act(async () =>
          button('conversation.toolApproval.sendAnyway').click(),
        );
      }
      expect(editor()).toBeNull();
      expect(sent('conversation/resendQuery')).toHaveLength(1);
      expect(sent('fetchAnswer')).toMatchObject([
        { payload: { question: draft, indx: 0 } },
      ]);
      expect(sent('fetchAnswer')[0].payload.skipPauseExpiresAt).toBe(
        dismiss === 'turn change' ? undefined : deadline,
      );
    },
  );

  it('warns before sending over pending calls, and cancel sends nothing', async () => {
    state.conversation.queries = [approval];
    await act(async () => root.render(<Conversation />));
    await act(async () => send('A different task'));
    expect(sent('fetchAnswer')).toHaveLength(0);
    expect(document.body.textContent).toContain(
      'conversation.toolApproval.skipWarning',
    );
    await act(async () => button('cancel').click());
    expect(sent('fetchAnswer')).toHaveLength(0);
    expect(sent('conversation/addQuery')).toHaveLength(0);
    await act(async () => send('A different task'));
    await act(async () =>
      button('conversation.toolApproval.sendAnyway').click(),
    );
    expect(sent('fetchAnswer')).toHaveLength(1);
    expect(sent('fetchAnswer')[0].payload.skipPauseExpiresAt).toBe(deadline);
    expect(sent('conversation/addQuery')).toHaveLength(1);
  });

  it('binds a retry of an earlier message to the last visible pause', async () => {
    state.conversation.queries = [
      { prompt: 'Retry me', error: 'Earlier failure' },
      {
        ...approval,
        tool_calls: [
          {
            ...approval.tool_calls[0],
            call_id: 'done',
            status: 'completed',
            expires_at: '2099-06-01T10:11:12.123455+00:00',
          },
          ...approval.tool_calls,
        ],
      },
      { prompt: 'summary', compressionSummary: true },
    ];
    await act(async () => root.render(<Conversation />));
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[aria-label="conversation.retry"]')!
        .click(),
    );
    expect(sent('conversation/resendQuery')).toHaveLength(0);
    await act(async () =>
      button('conversation.toolApproval.sendAnyway').click(),
    );
    expect(sent('fetchAnswer')).toMatchObject([
      {
        payload: {
          question: 'Retry me',
          indx: 0,
          skipPauseExpiresAt: deadline,
        },
      },
    ]);
  });

  it('starts a fresh turn after confirming a send over a refused approval', async () => {
    state.conversation.queries = [{ ...approval, error: 'Earlier refusal' }];
    await act(async () => root.render(<Conversation />));
    await act(async () => send('New task'));
    await act(async () =>
      button('conversation.toolApproval.sendAnyway').click(),
    );
    expect(sent('conversation/addQuery')).toHaveLength(1);
    expect(sent('conversation/resendQuery')).toHaveLength(0);
  });

  it('warns when attachments turn a typed answer into a new message', async () => {
    state.upload.attachments = [
      {
        id: 'file',
        fileName: 'notes.txt',
        status: 'completed',
        draftKey: composerDraftKey({ token: null, conversationId: 'conv-1' }),
      },
    ];
    await act(async () => root.render(<Conversation />));
    await act(async () => send('Q3, see notes'));
    expect(sent('fetchAnswer')).toHaveLength(0);
    expect(sent('resumeQuestion')).toHaveLength(0);
    expect(sent('upload/clearAttachments')).toHaveLength(0);
    await act(async () =>
      button('conversation.toolApproval.sendAnyway').click(),
    );
    expect(sent('fetchAnswer')[0].payload).toMatchObject({
      attachmentIds: ['file'],
      skipPauseExpiresAt: deadline,
    });
  });

  it('drops a confirmation if the pending turn changes in another tab', async () => {
    state.conversation.queries = [approval];
    await act(async () => root.render(<Conversation />));
    await act(async () => send('A different task'));
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();
    state.conversation.queries = [{ prompt: 'other' }];
    await act(async () => root.render(<Conversation />));
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(sent('fetchAnswer')).toHaveLength(0);
    await act(async () => send('Unrelated task'));
    expect(sent('fetchAnswer')).toHaveLength(1);
    expect(sent('fetchAnswer')[0].payload.skipPauseExpiresAt).toBeUndefined();
  });

  it('retries a failed reload without resending over an unseen pause', async () => {
    state.conversation.queries = [
      {
        prompt: 'Unsent',
        error: 'This request is no longer pending.',
        errorCode: 'tool_call_not_pending',
      },
    ];
    await act(async () => root.render(<Conversation />));
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[aria-label="conversation.retry"]')!
        .click(),
    );
    expect(sent('fetchAnswer')).toHaveLength(0);
    expect(sent('conversation/resendQuery')).toHaveLength(0);
    expect(sent('reloadAfterRejectedSkip')).toMatchObject([
      { payload: { id: 'conv-1', question: 'Unsent' } },
    ]);
  });

  it('retires an open chat at its stored deadline, without resetting it on reopen', async () => {
    vi.useFakeTimers();
    try {
      const expires_at = '2026-11-30T10:00:00Z';
      vi.setSystemTime(Date.parse(expires_at) - 48 * 3_600_000);
      state.conversation.queries = [
        { ...paused, tool_calls: [{ ...paused.tool_calls[0], expires_at }] },
      ];
      await act(async () => root.render(<Conversation />));
      await act(async () => vi.advanceTimersByTime(48 * 3_600_000 - 1));
      expect(sent('conversation/expireToolPause')).toHaveLength(0);
      await act(async () => vi.advanceTimersByTime(100));
      expect(sent('conversation/expireToolPause')).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps the usual prompt once nothing waits', async () => {
    state.conversation.queries = [{ prompt: 'hi', response: 'Hello.' }];
    await act(async () => root.render(<Conversation />));
    expect(composer.props?.placeholder).toBeUndefined();
  });
});
