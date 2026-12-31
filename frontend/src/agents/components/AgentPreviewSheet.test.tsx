import { act } from 'react';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const dispatch = vi.fn();
vi.mock('react-redux', () => ({ useDispatch: () => dispatch }));
vi.mock('@/components/ArtifactPanel', () => ({
  default: (props: {
    artifactId: string;
    backLabel?: string;
    onBack?: () => void;
  }) => (
    <button
      type="button"
      data-testid="artifact"
      data-back={props.backLabel}
      onClick={props.onBack}
    >
      {props.artifactId}
    </button>
  ),
}));
vi.mock('../../conversation/ArtifactsPanel', () => ({ default: () => null }));
import { createRoot, type Root } from 'react-dom/client';

import AgentPreviewSheet, { usePreviewArtifacts } from './AgentPreviewSheet';

function OpensAnArtifact() {
  const artifacts = usePreviewArtifacts();
  return (
    <button
      type="button"
      data-testid="open"
      onClick={() =>
        artifacts?.openArtifact({ id: 'a1', toolName: '', version: 2 })
      }
    >
      open
    </button>
  );
}

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('AgentPreviewSheet', () => {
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

  const render = async () => {
    await act(async () => {
      root.render(
        <AgentPreviewSheet
          open
          onOpenChange={() => undefined}
          title="Preview"
          description="Carrier onboarding FAQ"
          actions={<span data-testid="action">Running</span>}
        >
          <div data-testid="body">Chat</div>
        </AgentPreviewSheet>,
      );
    });
  };

  // No room for a docked panel beside the drawer: the artifact takes it over,
  // and the preview stays mounted underneath so a running answer streams on.
  it('shows an opened artifact in place of the preview, with Back to the run', async () => {
    await act(async () => {
      root.render(
        <AgentPreviewSheet open onOpenChange={() => undefined} title="Preview">
          <div data-testid="body">
            <OpensAnArtifact />
          </div>
        </AgentPreviewSheet>,
      );
    });
    const body = () =>
      document.querySelector('[data-testid="body"]') as HTMLElement;
    await act(async () =>
      (
        document.querySelector('[data-testid="open"]') as HTMLButtonElement
      ).click(),
    );
    const artifact = document.querySelector(
      '[data-testid="artifact"]',
    ) as HTMLButtonElement;
    expect(artifact.textContent).toBe('a1');
    expect(artifact.dataset.back).toBe('agents.workflow.preview.backToRun');
    expect(document.body.textContent).not.toContain('Preview');
    expect(body().parentElement?.className).toContain('hidden');

    await act(async () => artifact.click());
    expect(document.querySelector('[data-testid="artifact"]')).toBeNull();
    expect(body().parentElement?.className).not.toContain('hidden');
  });

  // The card that opened it is hidden under the artifact; Back puts the
  // keyboard back on it.
  it('returns focus to the card that opened the artifact on Back', async () => {
    await act(async () => {
      root.render(
        <AgentPreviewSheet open onOpenChange={() => undefined} title="Preview">
          <div data-testid="body">
            <OpensAnArtifact />
          </div>
        </AgentPreviewSheet>,
      );
    });
    const opener = document.querySelector(
      '[data-testid="open"]',
    ) as HTMLButtonElement;
    opener.focus();
    await act(async () => opener.click());
    const artifact = document.querySelector(
      '[data-testid="artifact"]',
    ) as HTMLButtonElement;
    artifact.focus();
    await act(async () => artifact.click());
    expect(document.activeElement).toBe(opener);
  });

  it('is a right Sheet at the workflow preview widths', async () => {
    await render();
    const content = document.querySelector<HTMLElement>(
      '[data-slot="sheet-content"]',
    )!;
    expect(content.dataset.side).toBe('right');
    expect(content.className).toContain('lg:max-w-[800px]');
    expect(content.className).toContain('p-0');
  });

  it('titles the drawer with SheetTitle and SheetDescription', async () => {
    await render();
    expect(
      document.querySelector('[data-slot="sheet-title"]')?.textContent,
    ).toBe('Preview');
    expect(
      document.querySelector('[data-slot="sheet-description"]')?.textContent,
    ).toBe('Carrier onboarding FAQ');
  });

  it('keeps the header actions before Close in the fixed header', async () => {
    await render();
    const header = document.querySelector('[data-slot="panel-header"]')!;
    const action = header.querySelector('[data-testid="action"]')!;
    const close = header.querySelector<HTMLElement>(
      '[aria-label="sidePanel.close"]',
    )!;
    expect(close).not.toBeNull();
    // The controls can wrap below the title without changing tab order.
    expect(action.compareDocumentPosition(close)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    expect(
      header.contains(document.querySelector('[data-slot="sheet-title"]')),
    ).toBe(true);
    // No hand-built clearance for an absolute X any more.
    expect(document.querySelector('.pr-12')).toBeNull();
  });

  it('closes from the header X', async () => {
    const onOpenChange = vi.fn();
    await act(async () => {
      root.render(
        <AgentPreviewSheet open onOpenChange={onOpenChange} title="Preview">
          <div />
        </AgentPreviewSheet>,
      );
    });
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[aria-label="sidePanel.close"]')!
        .click(),
    );
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('keeps the running status and New chat together in the responsive header row', async () => {
    await act(async () => {
      root.render(
        <AgentPreviewSheet
          open
          onOpenChange={() => undefined}
          title="Preview"
          running
          actions={<button type="button">New chat</button>}
        >
          <div />
        </AgentPreviewSheet>,
      );
    });
    const row = document.querySelector('[data-slot="panel-metadata"]');
    expect(row?.querySelector('button')?.textContent).toBe('New chat');
    const badge = row!.querySelector<HTMLElement>('[data-slot="badge"]')!;
    expect(badge.dataset.variant).toBe('info');
    expect(badge.dataset.statusLevel).toBe('progress');
    expect(badge.textContent).toBe('agents.schedules.status.running');
  });

  // The toast stack moves bottom-left while any agent preview is open.
  it('reports whether it is open, and closed when it goes away', async () => {
    dispatch.mockClear();
    await render();
    expect(dispatch).toHaveBeenCalledWith({
      type: 'workflowPreview/setPreviewOpen',
      payload: true,
    });
    await act(async () => root.unmount());
    root = createRoot(container);
    expect(dispatch).toHaveBeenLastCalledWith({
      type: 'workflowPreview/setPreviewOpen',
      payload: false,
    });
  });

  it('renders the body under a separator on the sheet surface', async () => {
    await render();
    const body = document.querySelector('[data-testid="body"]')!;
    expect(body.textContent).toBe('Chat');
    expect(document.querySelector('[data-slot="separator"]')).not.toBeNull();
    const content = document.querySelector('[data-slot="sheet-content"]')!;
    expect(content.querySelector('.bg-card')).toBeNull();
  });
});
