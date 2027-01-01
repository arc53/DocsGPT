import { act, useContext, useEffect } from 'react';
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
    conversationId: null as string | null,
    queries: [] as {
      prompt: string;
      errorCode?: string;
      compressionSummary?: boolean;
      tool_calls?: { [key: string]: string }[];
    }[],
    status: 'idle',
  },
  upload: { attachments: [] },
};
const media = { isMobile: false, isDesktop: true };
const promptJump = vi.fn();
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
  useMediaQuery: () => media,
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
vi.mock('./ArtifactsPanel', () => ({
  default: ({
    onOpenChange,
    onScrollToPrompt,
  }: {
    onOpenChange: (open: OpenArtifactRequest) => void;
    onScrollToPrompt?: (index: number) => void;
  }) => (
    <>
      <button
        type="button"
        data-testid="scroll-to-prompt"
        onClick={() => onScrollToPrompt?.(0)}
      />
      <button
        type="button"
        data-testid="open-row"
        onClick={() => onOpenChange({ id: 'f1', toolName: '', kind: 'pdf' })}
      />
    </>
  ),
}));
// The sources panel's header, so its X closes the docked slot.
vi.mock('./SourcesPanel', async () => {
  const { PanelHeader } = await import('../components/ui/side-panel');
  return { default: () => <PanelHeader title="Sources" /> };
});
// The message list opens things in the slot and reports the layout it is given.
vi.mock('./ConversationMessages', async () => {
  const { ChatCompanionContext } = await import('./chatCompanion');
  return {
    default: ({
      isSplitView,
      registerPromptJump,
      onOpenArtifact,
    }: {
      isSplitView: boolean;
      onOpenArtifact: (request: OpenArtifactRequest) => void;
      registerPromptJump?: (jump: ((index: number) => void) | null) => void;
    }) => {
      const companion = useContext(ChatCompanionContext);
      useEffect(() => {
        registerPromptJump?.(promptJump);
        return () => registerPromptJump?.(null);
      }, [registerPromptJump]);
      return (
        <div data-slot="message-scroller-viewport">
          <div data-message-id="q-0" data-testid="prompt-0" />
          <button
            type="button"
            data-testid="messages"
            data-split={String(isSplitView)}
            onClick={() => companion?.openSources?.([])}
          />
          <button
            type="button"
            data-testid="open-artifacts"
            onClick={() => companion?.openArtifactList?.([], 'answer-1')}
          />
          {(['spreadsheet', 'note'] as const).map((kind) => (
            <button
              key={kind}
              type="button"
              data-testid={`open-${kind}`}
              onClick={() => onOpenArtifact({ id: kind, toolName: '', kind })}
            />
          ))}
        </div>
      );
    },
  };
});

import type { OpenArtifactRequest } from './artifactCards';
import Conversation from './Conversation';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.useFakeTimers();
  promptJump.mockReset();
  state.preference.selectedModel = null;
  state.preference.modelFallback = null;
  state.conversation.queries = [];
  state.conversation.conversationId = null;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
  media.isMobile = false;
  media.isDesktop = true;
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
  const press = (id: string) =>
    act(async () =>
      container
        .querySelector<HTMLButtonElement>(`[data-testid="${id}"]`)!
        .click(),
    );
  const width = () =>
    container.querySelector<HTMLElement>('[data-slot="side-panel"]')?.dataset
      .width;

  describe('with 1200px for the chat', () => {
    beforeEach(() => {
      vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(
        1200,
      );
    });
    afterEach(() => vi.restoreAllMocks());

    it('opens a file at half, and a note, a todo or sources at 480px', async () => {
      await act(async () => root.render(<Conversation />));
      await press('open-spreadsheet');
      expect(width()).toBe('600');
      await press('open-note');
      expect(width()).toBe('480');
      await press('open-spreadsheet');
      expect(width()).toBe('600');
      await press('messages');
      expect(width()).toBe('480');
    });

    it("lists an answer's files at the width they open at", async () => {
      await act(async () => root.render(<Conversation />));
      await press('open-artifacts');
      expect(width()).toBe('600');
      await press('open-row');
      expect(width()).toBe('600');
    });

    it('opens a todo it just wrote at 480px', async () => {
      await act(async () => root.render(<Conversation />));
      state.conversation.queries = [
        {
          prompt: 'Plan it',
          tool_calls: [
            { artifact_id: 't1', tool_name: 'todo_list', status: 'completed' },
          ],
        },
      ];
      await act(async () => root.render(<Conversation />));
      expect(width()).toBe('480');
    });

    // The closing panel still shows the file, so it keeps the file's width.
    it('keeps its width while it closes', async () => {
      await act(async () => root.render(<Conversation />));
      await press('open-artifacts');
      state.conversation.conversationId = 'another-chat';
      await act(async () => root.render(<Conversation />));
      expect(
        container.querySelector<HTMLElement>('[data-slot="side-panel"]')!
          .dataset.state,
      ).toBe('closed');
      expect(width()).toBe('600');
    });
  });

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

  it('keeps the sheet open when jumping to the prompt on a phone', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    await act(async () => root.render(<Conversation />));

    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-testid="open-artifacts"]')!
        .click(),
    );
    expect(
      document.querySelector('[data-slot="sheet-content"]'),
    ).not.toBeNull();

    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="scroll-to-prompt"]')!
        .click(),
    );

    expect(
      document.querySelector('[data-slot="sheet-content"]'),
    ).not.toBeNull();
    expect(promptJump).toHaveBeenCalledWith(0);
  });

  it('jumps straight to the prompt on desktop', async () => {
    await act(async () => root.render(<Conversation />));

    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-testid="open-artifacts"]')!
        .click(),
    );
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-testid="scroll-to-prompt"]')!
        .click(),
    );

    expect(promptJump).toHaveBeenCalledWith(0);
    expect(container.querySelector('[data-slot="side-panel"]')).not.toBeNull();
  });
});
