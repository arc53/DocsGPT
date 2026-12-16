import { act, useContext } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const dispatch = vi.hoisted(() => vi.fn());
const state = {
  preference: { token: null, selectedAgent: null, agents: [] },
  conversation: { conversationId: null, queries: [], status: 'idle' },
  upload: {
    attachments: [] as {
      id: string;
      fileName: string;
      status: string;
      attachmentId: string;
      draftKey: string;
    }[],
  },
};
vi.mock('react-redux', () => ({
  useSelector: (selector: (s: typeof state) => unknown) =>
    selector({ ...state }),
  useDispatch: () => dispatch,
}));
vi.mock('react-router-dom', () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({}),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../hooks', () => ({
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));
const messageInputProps = vi.hoisted(() => ({
  current: null as Record<string, unknown> | null,
}));
vi.mock('../components/MessageInput', () => ({
  default: (props: Record<string, unknown>) => {
    messageInputProps.current = props;
    return null;
  },
}));
vi.mock('../components/ArtifactPanel', () => ({ default: () => null }));
vi.mock('./ArtifactsPanel', () => ({ default: () => null }));
// The sources panel's header, so its X closes the docked slot.
vi.mock('./SourcesPanel', async () => {
  const { PanelHeader } = await import('../components/ui/side-panel');
  return { default: () => <PanelHeader title="Sources" /> };
});
// The message list opens the sources and reports the layout it is given.
vi.mock('./ConversationMessages', async () => {
  const { ChatCompanionContext } = await import('./chatCompanion');
  return {
    default: ({ isSplitView }: { isSplitView: boolean }) => {
      const companion = useContext(ChatCompanionContext);
      return (
        <button
          type="button"
          data-testid="messages"
          data-split={String(isSplitView)}
          onClick={() => companion?.openSources?.([])}
        />
      );
    },
  };
});

import Conversation from './Conversation';
import { composerDraftKey } from '../components/message-input/composerDraft';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.useFakeTimers();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
});

const messages = () =>
  container.querySelector<HTMLElement>('[data-testid="messages"]')!;

describe('Conversation steering availability', () => {
  afterEach(() => {
    dispatch.mockClear();
    state.upload.attachments = [];
    state.conversation.queries = [];
    state.conversation.status = 'idle';
  });

  const render = async (queries: Array<Record<string, unknown>>) => {
    state.conversation.queries = queries as never;
    state.conversation.status = 'loading';
    await act(async () => root.render(<Conversation />));
    return messageInputProps.current;
  };

  it('offers steering when the server marks a chat turn as eligible', async () => {
    const props = await render([
      { prompt: 'hi', messageId: 'm1', steeringSupported: true },
    ]);
    expect(props?.onSteer).toBeTypeOf('function');
    // Ask Next stays on every path.
    expect(props?.onAskNext).toBeTypeOf('function');
  });

  it('leaves out steering on unsupported turns', async () => {
    const props = await render([
      { prompt: 'hi', messageId: 'm1', steeringSupported: false },
    ]);
    expect(props?.onSteer).toBeUndefined();
    expect(props?.onAskNext).toBeTypeOf('function');
  });

  it('leaves out steering until the answer has a message id', async () => {
    const props = await render([{ prompt: 'hi' }]);
    expect(props?.onSteer).toBeUndefined();
    expect(props?.onAskNext).toBeTypeOf('function');
  });

  it('moves the composer attachments with Ask Next', async () => {
    state.upload.attachments = [
      {
        id: 'local-file',
        attachmentId: 'file-1',
        fileName: 'report.pdf',
        status: 'completed',
        draftKey: composerDraftKey({ token: null, conversationId: null }),
      },
      {
        id: 'other-file',
        attachmentId: 'file-2',
        fileName: 'other.pdf',
        status: 'completed',
        draftKey: composerDraftKey({
          token: null,
          conversationId: 'another-chat',
        }),
      },
    ];
    const props = await render([{ prompt: 'hi' }]);
    dispatch.mockClear();
    (props?.onAskNext as (text: string) => void)('follow up');
    expect(dispatch).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({
        type: 'conversation/queueMessage',
        payload: {
          text: 'follow up',
          attachments: [{ id: 'file-1', fileName: 'report.pdf' }],
        },
      }),
    );
    expect(dispatch).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({
        type: 'upload/removeAttachment',
        payload: 'local-file',
      }),
    );
    expect(dispatch).toHaveBeenCalledTimes(2);
  });
});

describe('Conversation docked companion', () => {
  it('opens sources at the remembered artifact width', async () => {
    const key = 'docsgpt-side-panel:artifact';
    localStorage.setItem(key, JSON.stringify({ w: 575, full: false }));
    try {
      await act(async () => root.render(<Conversation />));
      await act(async () => messages().click());
      const panel = container.querySelector<HTMLElement>(
        '[data-slot="side-panel"]',
      )!;
      expect(panel.dataset.width).toBe('575');
      expect(
        panel.querySelector('[aria-label="sidePanel.expand"]'),
      ).not.toBeNull();
    } finally {
      localStorage.removeItem(key);
    }
  });

  it('keeps the split layout until the panel has shrunk out', async () => {
    await act(async () => root.render(<Conversation />));
    expect(messages().dataset.split).toBe('false');

    await act(async () => messages().click());
    expect(messages().dataset.split).toBe('true');

    await act(async () =>
      container
        .querySelector<HTMLButtonElement>(
          'button[aria-label="sidePanel.close"]',
        )!
        .click(),
    );
    // The columns widen with the panel, not while it is still shrinking.
    expect(messages().dataset.split).toBe('true');
    await act(async () => vi.advanceTimersByTime(300));
    expect(messages().dataset.split).toBe('false');
  });
});
