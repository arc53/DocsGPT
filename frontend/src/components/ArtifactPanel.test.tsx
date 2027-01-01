import { act, type ComponentProps, type ReactNode, useState } from 'react';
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

// The preview itself is FilePreview.test's.
type PreviewProps = ComponentProps<typeof FilePreview>;
const preview = vi.hoisted(() => ({ props: null as unknown }));
vi.mock('../filePreview/FilePreview', () => ({
  default: function Preview(props: PreviewProps) {
    preview.props = props;
    const [first] = useState(props.version);
    const [card, setCard] = useState<ReactNode>(null);
    return (
      <div data-preview={first}>
        {card ?? (
          <button
            onClick={() => {
              props.onKind(null);
              setCard(props.renderCard('why', () => setCard(null)));
            }}
          >
            fail
          </button>
        )}
      </div>
    );
  },
}));

import type FilePreview from '../filePreview/FilePreview';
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
          surface="artifact"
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
        (b) => b.getAttribute('aria-label') === 'components.artifact.restore',
      );

    await act(async () => {
      root.render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
          <ArtifactPanel artifactId="a1" version={1} conversationId="c1" />
        </SidePanel>,
      );
    });
    const header = container.querySelector('[data-slot="panel-header"]')!;
    expect(header.querySelector('[role="combobox"]')).not.toBeNull();
    expect(
      header.querySelector('[aria-label="components.artifact.download"]'),
    ).not.toBeNull();
    expect(header.contains(restore()!)).toBe(true);
    // Restore shows only while an older version is selected.
    expect(restore()).toBeDefined();

    await act(async () => {
      root.render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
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
        (b) => b.getAttribute('aria-label') === 'components.artifact.restore',
      );

    await act(async () => {
      root.render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
          <ArtifactPanel artifactId="a1" version={1} conversationId="c1" />
        </SidePanel>,
      );
    });
    await act(async () => {
      restore()!.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    await act(async () =>
      document.querySelector<HTMLElement>('[role=menuitem]')!.click(),
    );
    expect(restoreMock).not.toHaveBeenCalled();
    const confirm = Array.from(
      document.querySelectorAll<HTMLButtonElement>('[role=dialog] button'),
    ).find((button) => button.textContent === 'components.artifact.restore');
    await act(async () => confirm!.click());
    expect(restoreMock).toHaveBeenCalledWith('a1', 1, null);
    expect(documentMock).toHaveBeenCalledTimes(2);
    // v3 (the restored copy) is current and showing, so there is no Restore.
    expect(restore()).toBeUndefined();
  });

  it('says an artifact it cannot show is not found, as an EmptyState', async () => {
    await act(async () => {
      root.render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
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
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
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
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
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
  it('offers the same choice for a web picture in a saved Markdown note', async () => {
    documentMock.mockResolvedValue({ ok: false, status: 404 });
    const url = 'https://example.com/sales.png';
    legacyMock.mockResolvedValue({
      success: true,
      artifact: {
        artifact_type: 'note',
        data: { content: `# Results\n\n![Sales](${url})`, line_count: 3 },
      },
    });
    const renderNote = () =>
      act(async () => {
        root.render(
          <SidePanel
            variant="docked"
            surface="artifact"
            open
            onOpenChange={vi.fn()}
          >
            <ArtifactPanel artifactId="a2" conversationId="c1" />
          </SidePanel>,
        );
      });
    await renderNote();

    expect(container.textContent).toContain('Results');
    expect(container.querySelector('img')).toBeNull();
    const picture = [...container.querySelectorAll('button')].find(
      (button) => button.textContent === 'Sales',
    );
    await act(async () => picture!.click());
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog?.textContent).toContain(url);
    // An unrelated chat render must leave the reader's pending choice intact.
    await renderNote();
    expect(document.querySelector('[role="dialog"]')).toBe(dialog);
    expect(picture?.isConnected).toBe(true);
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
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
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

  it('scrolls to the prompt only for a version the user picks', async () => {
    const doc = {
      success: true,
      artifact: {
        id: 'a1',
        kind: 'document',
        title: 'QBR',
        current_version: 3,
        versions: [
          { version: 1, filename: 'qbr.pdf', mime_type: 'application/pdf' },
          { version: 2, filename: 'qbr.pdf', mime_type: 'application/pdf' },
          { version: 3, filename: 'qbr.pdf', mime_type: 'application/pdf' },
        ],
      },
    };
    documentMock.mockResolvedValue({ ok: true, json: async () => doc });
    restoreMock.mockResolvedValue({ ok: true });
    const onScrollToPrompt = vi.fn();
    const pick = async (version: number) => {
      await act(async () =>
        container
          .querySelector('[role="combobox"]')!
          .dispatchEvent(
            new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
          ),
      );
      const option = document.querySelectorAll('[role="option"]')[3 - version];
      await act(async () =>
        option.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
        ),
      );
    };

    await act(async () => {
      root.render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={vi.fn()}
        >
          <ArtifactPanel
            artifactId="a1"
            version={3}
            conversationId="c1"
            promptIndexForVersion={(_, version) =>
              version === 1 ? null : version + 10
            }
            onScrollToPrompt={onScrollToPrompt}
          />
        </SidePanel>,
      );
    });
    // Opening the artifact leaves the chat where it is.
    expect(onScrollToPrompt).not.toHaveBeenCalled();

    await pick(2);
    expect(onScrollToPrompt).toHaveBeenCalledTimes(1);
    expect(onScrollToPrompt).toHaveBeenCalledWith(12);

    // No turn in this chat made version 1.
    await pick(1);
    expect(onScrollToPrompt).toHaveBeenCalledTimes(1);

    // A restore reloads the panel on another version by itself.
    const loads = documentMock.mock.calls.length;
    const restore = Array.from(container.querySelectorAll('button')).find(
      (b) => b.getAttribute('aria-label') === 'components.artifact.restore',
    );
    await act(async () =>
      restore!.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      ),
    );
    await act(async () =>
      document.querySelector<HTMLElement>('[role=menuitem]')!.click(),
    );
    const confirm = Array.from(
      document.querySelectorAll<HTMLButtonElement>('[role=dialog] button'),
    ).find((button) => button.textContent === 'components.artifact.restore');
    await act(async () => confirm!.click());
    expect(documentMock.mock.calls.length).toBeGreaterThan(loads);
    expect(onScrollToPrompt).toHaveBeenCalledTimes(1);
  });

  describe('a file with a preview', () => {
    const DOCX =
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
    const open = async (
      versions: { filename: string; [more: string]: unknown }[],
    ) => {
      documentMock.mockResolvedValue({
        ok: true,
        json: async () => ({
          success: true,
          artifact: {
            id: 'a1',
            kind: 'file',
            title: 'Plan',
            current_version: versions.length,
            versions: versions.map((version, index) => ({
              size: 2048,
              ...version,
              version: index + 1,
            })),
          },
        }),
      });
      await act(async () =>
        root.render(
          <SidePanel
            variant="docked"
            surface="artifact"
            open
            onOpenChange={vi.fn()}
          >
            <ArtifactPanel artifactId="a1" conversationId="c1" />
          </SidePanel>,
        ),
      );
      // The preview is a part of the app of its own.
      await act(async () => {
        await import('../filePreview/FilePreview');
      });
    };
    const pick = async (index: number) => {
      const enter = () =>
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true });
      await act(async () =>
        container.querySelector('[role="combobox"]')!.dispatchEvent(enter()),
      );
      const options = document.querySelectorAll('[role="option"]');
      await act(async () => options[index].dispatchEvent(enter()));
    };
    const shown = () =>
      container.querySelector<HTMLElement>('[data-preview]')?.dataset.preview;
    const header = () => container.querySelector('[data-slot="panel-header"]')!;
    const notice = () => header().querySelector('[data-slot="status-mark"]');
    const isEdgeToEdge = () =>
      container
        .querySelector('[data-slot="panel-body"]')!
        .firstElementChild!.classList.contains('-m-6');
    const click = (text: string) =>
      act(async () =>
        [...container.querySelectorAll('button')]
          .find((button) => button.textContent === text)!
          .click(),
      );

    it.each([
      ['plan.docx', null],
      ['deck.PPTX', 'application/octet-stream'],
      ['costs.xlsx', null],
      ['report.pdf', 'application/pdf'],
      ['no-extension', DOCX],
    ])('shows %s edge to edge', async (filename, mime_type) => {
      await open([{ filename, mime_type }]);
      expect(preview.props).toMatchObject({
        artifactId: 'a1',
        version: 1,
        size: 2048,
        name: filename,
      });
      expect(shown()).toBe('1');
      expect(isEdgeToEdge()).toBe(true);
    });

    it.each([
      ['old.doc', 'application/msword'],
      ['macros.xlsm', 'application/vnd.ms-excel.sheet.macroEnabled.12'],
      ['data.zip', 'application/zip'],
    ])('keeps the download card for %s', async (filename, mime_type) => {
      await open([{ filename, mime_type }]);
      expect(shown()).toBeUndefined();
      expect(notice()).toBeNull();
      expect(isEdgeToEdge()).toBe(false);
      const panelBody = container.querySelector('[data-slot="panel-body"]')!;
      expect(panelBody.textContent).toBe(`${filename}2 KB`);
      expect(
        panelBody.querySelector('[aria-label="components.artifact.download"]'),
      ).not.toBeNull();
    });

    it('starts over for another version', async () => {
      await open([{ filename: 'a.docx' }, { filename: 'b.docx' }]);
      expect(shown()).toBe('2');
      await pick(1);
      expect(shown()).toBe('1');
      expect(preview.props).toMatchObject({ version: 1, name: 'a.docx' });
    });

    it('says next to the kind that the preview can differ', async () => {
      await open([{ filename: 'plan.docx' }]);
      expect(header().textContent).toContain(
        'conversation.artifacts.kind.document',
      );
      expect(notice()?.getAttribute('aria-label')).toBe(
        'components.artifact.file.differs',
      );
      expect(notice()?.getAttribute('data-level')).toBe('info');
    });

    it('does not say it of a PDF', async () => {
      await open([{ filename: 'plan.pdf' }]);
      expect(shown()).toBe('1');
      expect(notice()).toBeNull();
    });

    // Kind and notice are of the version on screen, not of the newest.
    it('follows the version that is shown', async () => {
      await open([
        { filename: 'costs.xlsx', produced_by: { tool: 'run_code' } },
        {
          filename: 'costs.docx',
          produced_by: { tool: 'artifact_generator' },
        },
      ]);
      expect(header().textContent).toContain('kind.document');
      expect(notice()).toBeNull();
      await pick(1);
      expect(header().textContent).toContain('kind.spreadsheet');
      expect(notice()).not.toBeNull();
    });

    it('goes by what the file is, not by its name', async () => {
      await open([{ filename: 'plan.docx' }]);
      await act(async () => (preview.props as PreviewProps).onKind('pdf'));
      expect(header().textContent).toContain('kind.pdf');
      expect(notice()).toBeNull();
      await act(async () => (preview.props as PreviewProps).onKind('xlsx'));
      expect(header().textContent).toContain('kind.spreadsheet');
      expect(notice()).not.toBeNull();
    });

    it('gives way to the card with the reason and what can be done', async () => {
      await open([{ filename: 'plan.docx' }]);
      await click('fail');
      expect(notice()).toBeNull();
      expect(isEdgeToEdge()).toBe(false);
      const card = container.querySelector('[data-preview]')!;
      expect(card.textContent).toContain('plan.docx');
      expect(card.querySelector('[role="status"]')?.textContent).toBe('why');
      expect(
        [...card.querySelectorAll('button')].map((one) => one.textContent),
      ).toEqual(['actions.retry', 'components.artifact.download']);
      await click('actions.retry');
      expect(container.querySelector('[role="status"]')).toBeNull();
    });
  });
});
