import { act, useContext, useEffect } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const state = {
  preference: { token: null, selectedAgent: null, agents: [] },
  conversation: { conversationId: null, queries: [], status: 'idle' },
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
vi.mock('../components/MessageInput', () => ({ default: () => null }));
vi.mock('../components/ArtifactPanel', () => ({ default: () => null }));
vi.mock('./ArtifactsPanel', () => ({
  default: ({
    onScrollToPrompt,
  }: {
    onScrollToPrompt?: (index: number) => void;
  }) => (
    <button
      type="button"
      data-testid="scroll-to-prompt"
      onClick={() => onScrollToPrompt?.(0)}
    />
  ),
}));
// The sources panel's header, so its X closes the docked slot.
vi.mock('./SourcesPanel', async () => {
  const { PanelHeader } = await import('../components/ui/side-panel');
  return { default: () => <PanelHeader title="Sources" /> };
});
// The message list opens the sources and reports the layout it is given.
vi.mock('./ConversationMessages', async () => {
  const { ChatCompanionContext } = await import('./chatCompanion');
  return {
    default: ({
      isSplitView,
      registerPromptJump,
    }: {
      isSplitView: boolean;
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
        </div>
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
  promptJump.mockReset();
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

describe('Conversation docked companion', () => {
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

  it('closes the sheet before jumping to the prompt on a phone', async () => {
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
    await act(async () => vi.advanceTimersByTime(20));

    expect(document.querySelector('[data-slot="sheet-content"]')).toBeNull();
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
