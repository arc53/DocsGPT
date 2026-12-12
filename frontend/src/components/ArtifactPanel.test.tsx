import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('react-redux', () => ({
  useSelector: () => null,
}));

vi.mock('../hooks', () => ({
  useDarkTheme: () => [false],
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));

const documentMock = vi.fn();
const legacyMock = vi.fn();
const restoreMock = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    getDocumentArtifact: (...args: unknown[]) => documentMock(...args),
    getArtifact: (...args: unknown[]) => legacyMock(...args),
    downloadArtifact: () => new Promise(() => undefined),
    restoreArtifactVersion: (...args: unknown[]) => restoreMock(...args),
  },
}));

import ArtifactPanel from './ArtifactPanel';
import { SidePanel } from './ui/side-panel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('ArtifactPanel', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    documentMock.mockReset();
    legacyMock.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  // The artifact is the chat's docked side panel: one header with its title,
  // Expand and the one X; the content owns its scroller.
  it('heads the docked panel with its title, Expand and one X', async () => {
    documentMock.mockResolvedValue({ ok: false, status: 500 });
    legacyMock.mockRejectedValue(new Error('offline'));
    await act(async () => {
      root.render(
        <SidePanel
          variant="docked"
          expandable="artifact"
          open
          onOpenChange={vi.fn()}
        >
          <ArtifactPanel artifactId="a1" conversationId="c1" />
        </SidePanel>,
      );
    });
    const header = container.querySelector('[data-slot="panel-header"]')!;
    expect(header.querySelector('h2')?.textContent).toBe(
      'components.artifact.fallbackTitle',
    );
    expect(
      header.querySelectorAll('button[aria-label="sidePanel.close"]'),
    ).toHaveLength(1);
    expect(
      header.querySelector('[aria-label="sidePanel.expand"]'),
    ).not.toBeNull();
    const body = container.querySelector('[data-slot="panel-body"]')!;
    expect(body.className).toContain('overflow-hidden');
  });

  // A card names the version its turn made; the panel opens on that one.
  it('opens on the version it is asked for, else the current one', async () => {
    const doc = {
      success: true,
      artifact: {
        id: 'a1',
        kind: 'document',
        title: 'QBR',
        current_version: 2,
        versions: [
          { version: 1, filename: 'qbr.pdf', mime_type: 'application/pdf' },
          { version: 2, filename: 'qbr.pdf', mime_type: 'application/pdf' },
        ],
      },
    };
    documentMock.mockResolvedValue({ ok: true, json: async () => doc });
    const restore = () =>
      Array.from(container.querySelectorAll('button')).find(
        (b) => b.textContent === 'components.artifact.restore',
      );

    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel artifactId="a1" version={1} conversationId="c1" />
        </SidePanel>,
      );
    });
    // Restore shows only while an older version is selected.
    expect(restore()).toBeDefined();

    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel artifactId="a1" version={9} conversationId="c1" />
        </SidePanel>,
      );
    });
    expect(restore()).toBeUndefined();
  });

  // Restoring makes a new current version; the panel shows it, not the
  // version the card named.
  it('shows the restored version after a restore from a card', async () => {
    const versions = [1, 2, 3].map((version) => ({
      version,
      filename: 'qbr.pdf',
      mime_type: 'application/pdf',
    }));
    const doc = (current: number) => ({
      ok: true,
      json: async () => ({
        success: true,
        artifact: {
          id: 'a1',
          kind: 'document',
          title: 'QBR',
          current_version: current,
          versions: versions.slice(0, current),
        },
      }),
    });
    documentMock.mockResolvedValueOnce(doc(2)).mockResolvedValueOnce(doc(3));
    restoreMock.mockResolvedValue({ ok: true });
    const restore = () =>
      Array.from(container.querySelectorAll('button')).find(
        (b) => b.textContent === 'components.artifact.restore',
      );

    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel artifactId="a1" version={1} conversationId="c1" />
        </SidePanel>,
      );
    });
    await act(async () => restore()!.click());
    expect(restoreMock).toHaveBeenCalledWith('a1', 1, null);
    expect(documentMock).toHaveBeenCalledTimes(2);
    // v3 (the restored copy) is current and showing, so there is no Restore.
    expect(restore()).toBeUndefined();
  });

  it('says an artifact it cannot show is not found, as an EmptyState', async () => {
    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel artifactId={null} conversationId="c1" />
        </SidePanel>,
      );
    });
    const empty = container.querySelector('[data-slot="empty-state"]');
    expect(empty?.textContent).toBe('components.artifact.notFound');
    expect(empty?.getAttribute('data-size')).toBe('sm');
  });

  // Like its card: the title, then what kind of file it is.
  it('names the kind of file under the title', async () => {
    documentMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        artifact: {
          id: 'a1',
          kind: 'document',
          title: 'QBR',
          current_version: 1,
          versions: [
            { version: 1, filename: 'qbr.pdf', mime_type: 'application/pdf' },
          ],
        },
      }),
    });
    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel artifactId="a1" conversationId="c1" />
        </SidePanel>,
      );
    });
    const header = container.querySelector('[data-slot="panel-header"]')!;
    expect(header.textContent).toContain('QBR');
    expect(header.textContent).toContain('conversation.artifacts.kind.pdf');
  });

  it('shows a failed load as an alert with Retry that refetches', async () => {
    documentMock.mockResolvedValue({ ok: false, status: 500 });
    legacyMock.mockRejectedValue(new Error('offline'));

    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel artifactId="a1" conversationId="c1" />
        </SidePanel>,
      );
    });

    const alert = container.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('components.artifact.fetchFailed');
    expect(documentMock).toHaveBeenCalledTimes(1);

    const retry = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    );
    // The shared EmptyState Retry: an outline sm pill.
    expect(retry!.dataset.shape).toBe('pill');
    await act(async () => retry!.click());
    expect(documentMock).toHaveBeenCalledTimes(2);
  });
  // L9: the raw-JSON fallback is a code block in the padded panel, so it is a
  // filled Card around the mono recipe and scrolls inside the panel.
  it('shows an unknown artifact type as a filled Card code block', async () => {
    documentMock.mockResolvedValue({ ok: false, status: 404 });
    legacyMock.mockResolvedValue({
      success: true,
      artifact: { artifact_type: 'mystery', data: { value: 42 } },
    });

    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel artifactId="a2" conversationId="c1" />
        </SidePanel>,
      );
    });

    const pre = container.querySelector('pre')!;
    expect(pre.textContent).toContain('"mystery"');
    expect(pre.className.split(' ')).toEqual(
      expect.arrayContaining([
        'font-mono',
        'text-xs',
        'whitespace-pre-wrap',
        'wrap-break-word',
      ]),
    );
    // ui/code-block CodeBlock: the scroller sits inside the Card's padding.
    expect(pre.parentElement!.className).toContain('overflow-auto');
    const card = pre.parentElement!.parentElement!;
    expect(card.getAttribute('data-slot')).toBe('card');
    expect(card.getAttribute('data-variant')).toBe('filled');
    expect(card.getAttribute('data-padding')).toBe('sm');
  });

  it('scrolls to the prompt that produced the version it shows', async () => {
    documentMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        artifact: {
          id: 'a1',
          kind: 'document',
          title: 'QBR',
          current_version: 2,
          versions: [
            { version: 1, filename: 'qbr.pdf', mime_type: 'application/pdf' },
            { version: 2, filename: 'qbr.pdf', mime_type: 'application/pdf' },
          ],
        },
      }),
    });
    const promptIndexForVersion = vi.fn().mockReturnValue(3);
    const onScrollToPrompt = vi.fn();

    await act(async () => {
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel
            artifactId="a1"
            version={2}
            conversationId="c1"
            promptIndexForVersion={promptIndexForVersion}
            onScrollToPrompt={onScrollToPrompt}
          />
        </SidePanel>,
      );
    });

    expect(promptIndexForVersion).toHaveBeenCalledWith('a1', 2);
    const scroll = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'components.artifact.scrollToPrompt',
    );
    expect(scroll).toBeDefined();
    await act(async () => scroll!.click());
    expect(onScrollToPrompt).toHaveBeenCalledWith(3);
  });

  it('steps a full-width panel back before scrolling to the prompt', async () => {
    localStorage.setItem('docsgpt-side-panel:artifact', 'full');
    documentMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        artifact: {
          id: 'a1',
          kind: 'document',
          title: 'QBR',
          current_version: 1,
          versions: [
            { version: 1, filename: 'qbr.pdf', mime_type: 'application/pdf' },
          ],
        },
      }),
    });
    const onScrollToPrompt = vi.fn();

    await act(async () => {
      root.render(
        <SidePanel
          variant="docked"
          expandable="artifact"
          open
          onOpenChange={vi.fn()}
        >
          <ArtifactPanel
            artifactId="a1"
            version={1}
            conversationId="c1"
            promptIndexForVersion={() => 2}
            onScrollToPrompt={onScrollToPrompt}
          />
        </SidePanel>,
      );
    });

    const aside = container.querySelector<HTMLElement>(
      '[data-slot="side-panel"]',
    )!;
    expect(aside.dataset.width).toBe('full');
    const scroll = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'components.artifact.scrollToPrompt',
    );
    vi.useFakeTimers();
    try {
      await act(async () => scroll!.click());
      expect(aside.dataset.width).toBe('half');
      // The jump waits for the page beside the panel to have its new width,
      // so the prompt is measured in the layout it lands in.
      expect(onScrollToPrompt).not.toHaveBeenCalled();
      await act(async () => vi.advanceTimersByTime(300));
      expect(onScrollToPrompt).toHaveBeenCalledWith(2);
    } finally {
      vi.useRealTimers();
    }
    localStorage.removeItem('docsgpt-side-panel:artifact');
  });

  const docResponse = (id: string) => ({
    ok: true,
    json: async () => ({
      success: true,
      artifact: {
        id,
        kind: 'document',
        title: 'QBR',
        current_version: 1,
        versions: [
          { version: 1, filename: 'qbr.pdf', mime_type: 'application/pdf' },
        ],
      },
    }),
  });

  const scrollAction = () =>
    Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'components.artifact.scrollToPrompt',
    );

  it('closing the panel before the settle delay does not jump', async () => {
    localStorage.setItem('docsgpt-side-panel:artifact', 'full');
    documentMock.mockResolvedValue(docResponse('a1'));
    const onScrollToPrompt = vi.fn();
    const renderPanel = (open: boolean) =>
      root.render(
        <SidePanel
          variant="docked"
          expandable="artifact"
          open={open}
          onOpenChange={vi.fn()}
        >
          <ArtifactPanel
            artifactId="a1"
            version={1}
            conversationId="c1"
            promptIndexForVersion={() => 2}
            onScrollToPrompt={onScrollToPrompt}
          />
        </SidePanel>,
      );

    try {
      await act(async () => {
        renderPanel(true);
      });
      vi.useFakeTimers();
      await act(async () => scrollAction()!.click());
      expect(onScrollToPrompt).not.toHaveBeenCalled();

      // No one is left to see the jumped-to prompt once the panel closes.
      await act(async () => {
        renderPanel(false);
      });
      await act(async () => vi.advanceTimersByTime(300));
      expect(onScrollToPrompt).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
      localStorage.removeItem('docsgpt-side-panel:artifact');
    }
  });

  it('switching artifacts before the delay does not jump the old prompt', async () => {
    localStorage.setItem('docsgpt-side-panel:artifact', 'full');
    documentMock
      .mockResolvedValueOnce(docResponse('a1'))
      .mockResolvedValueOnce(docResponse('a2'));
    const onScrollToPrompt = vi.fn();
    const renderPanel = (artifactId: string) =>
      root.render(
        <SidePanel
          variant="docked"
          expandable="artifact"
          open
          onOpenChange={vi.fn()}
        >
          <ArtifactPanel
            artifactId={artifactId}
            version={1}
            conversationId="c1"
            promptIndexForVersion={() => 2}
            onScrollToPrompt={onScrollToPrompt}
          />
        </SidePanel>,
      );

    try {
      await act(async () => {
        renderPanel('a1');
      });
      vi.useFakeTimers();
      await act(async () => scrollAction()!.click());
      expect(onScrollToPrompt).not.toHaveBeenCalled();

      // The panel now shows another artifact: its turn is not this one's.
      await act(async () => {
        renderPanel('a2');
      });
      await act(async () => vi.advanceTimersByTime(300));
      expect(onScrollToPrompt).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
      localStorage.removeItem('docsgpt-side-panel:artifact');
    }
  });

  it('button hidden while the panel reloads', async () => {
    documentMock.mockResolvedValueOnce(docResponse('a1'));
    const onScrollToPrompt = vi.fn();
    const renderPanel = (artifactId: string) =>
      root.render(
        <SidePanel variant="docked" open onOpenChange={vi.fn()}>
          <ArtifactPanel
            artifactId={artifactId}
            version={1}
            conversationId="c1"
            promptIndexForVersion={() => 2}
            onScrollToPrompt={onScrollToPrompt}
          />
        </SidePanel>,
      );

    await act(async () => {
      renderPanel('a1');
    });
    expect(scrollAction()).toBeDefined();

    // A restore opens the next version while the old one is still in state;
    // the action would jump to a prompt for content that is being replaced.
    documentMock.mockReturnValueOnce(new Promise(() => undefined));
    await act(async () => {
      renderPanel('a2');
    });
    expect(scrollAction()).toBeUndefined();
  });
});
