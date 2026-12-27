import { act, useContext } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const state = {
  preference: {
    token: null,
    selectedAgent: null,
    agents: [],
    selectedModel: null as { id: string } | null,
    modelFallback: null as { modelId: string | null } | null,
  },
  conversation: {
    conversationId: null,
    queries: [] as {
      prompt: string;
      errorCode?: string;
      compressionSummary?: boolean;
    }[],
    status: 'idle',
  },
  upload: { attachments: [] },
};
vi.mock('react-redux', () => ({
  useSelector: (selector: (s: typeof state) => unknown) => selector(state),
  useDispatch: () => vi.fn(),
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
vi.mock('../components/MessageInput', () => ({
  default: ({ sendBlocked }: { sendBlocked: boolean }) => (
    <button data-testid="send" disabled={sendBlocked} />
  ),
}));
vi.mock('../Hero', () => ({
  HeroModelSelect: ({ requireChoice }: { requireChoice?: boolean }) => (
    <div data-testid="model-picker" data-require-choice={requireChoice} />
  ),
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

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.useFakeTimers();
  state.preference.selectedModel = null;
  state.preference.modelFallback = null;
  state.conversation.queries = [];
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

describe('Conversation model selection', () => {
  const send = () =>
    container.querySelector<HTMLButtonElement>('[data-testid="send"]')!;
  const picker = () => container.querySelector('[data-testid="model-picker"]');

  it('keeps the composer draft unsent until there is an available model', async () => {
    await act(async () => root.render(<Conversation />));
    expect(send().disabled).toBe(true);
    state.preference.selectedModel = { id: 'alternative' };
    await act(async () => root.render(<Conversation />));
    expect(send().disabled).toBe(false);
  });

  it('sends while the list cannot be loaded, and keeps the picker that retries it', async () => {
    state.preference.modelFallback = { modelId: null };
    state.conversation.queries = [{ prompt: 'Hello' }];
    await act(async () => root.render(<Conversation />));
    expect(send().disabled).toBe(false);
    expect(picker()).not.toBeNull();
  });

  it('offers a replacement in an open chat, including after a refusal by the server', async () => {
    state.conversation.queries = [{ prompt: 'Hello' }];
    await act(async () => root.render(<Conversation />));
    expect(picker()).not.toBeNull();
    state.preference.selectedModel = { id: 'alternative' };
    await act(async () => root.render(<Conversation />));
    expect(picker()).toBeNull();
    state.conversation.queries = [
      { prompt: 'Hello', errorCode: 'model_unavailable' },
      { prompt: 'Hidden summary', compressionSummary: true },
    ];
    await act(async () => root.render(<Conversation />));
    expect(picker()?.getAttribute('data-require-choice')).toBe('true');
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
