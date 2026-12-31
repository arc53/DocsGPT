import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      // The header totals: plural keys joined by the stats key.
      if (key === 'settings.sources.graphrag.view.stats' && opts) {
        return `${opts.entities} · ${opts.relationships}`;
      }
      if (key === 'settings.sources.graphrag.view.entityCount' && opts) {
        return `${opts.formatted} ${opts.count === 1 ? 'entity' : 'entities'}`;
      }
      if (key === 'settings.sources.graphrag.view.relationshipCount' && opts) {
        return `${opts.formatted} ${opts.count === 1 ? 'relationship' : 'relationships'}`;
      }
      if (key === 'settings.sources.graphrag.view.notExtracted' && opts) {
        return `${opts.formatted} not extracted`;
      }
      if (opts && 'pct' in opts) return `${key}:${opts.pct}`;
      return opts && 'count' in opts ? `${key}:${opts.count}` : key;
    },
  }),
}));

// The graph builds the SSE stream records (graphBuildSlice); the token reads
// null. `bus` is the notifications ring a page change's wait reads.
const { redux, bus, dispatch } = vi.hoisted(() => ({
  redux: { builds: {} as Record<string, unknown> },
  bus: { events: [] as unknown[], listeners: new Set<() => void>() },
  dispatch: vi.fn(),
}));
vi.mock('react-redux', () => {
  const store = {
    getState: () => ({ notifications: { recentEvents: bus.events } }),
    subscribe: (listener: () => void) => {
      bus.listeners.add(listener);
      return () => bus.listeners.delete(listener);
    },
  };
  return {
    useSelector: (selector: (state: unknown) => unknown) => {
      try {
        return (
          selector({ preference: {}, graphBuild: { builds: redux.builds } }) ??
          null
        );
      } catch {
        return null;
      }
    },
    useDispatch: () => dispatch,
    useStore: () => store,
  };
});

/** A terminal ingest event for the source, as the SSE stream adds it. */
const emitTerminal = (
  type: 'completed' | 'failed',
  taskId: string,
  extra: Record<string, unknown> = {},
) => {
  bus.events = [
    {
      id: `${Date.now()}-${bus.events.length}`,
      type: `source.ingest.${type}`,
      ts: new Date().toISOString(),
      scope: { kind: 'source', id: 'doc' },
      payload: { task_id: taskId, ...extra },
    },
    ...bus.events,
  ];
  for (const listener of Array.from(bus.listeners)) listener();
};

vi.mock('../../hooks', () => ({
  useDebouncedValue: (value: unknown) => value,
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));

// The canvas can't render in the DOM test environment.
vi.mock('react-force-graph-2d', () => ({
  default: () => <canvas data-testid="force-graph" />,
}));

vi.mock('../FileTree', async () => {
  const { createPortal } = await import('react-dom');
  const { useEffect } = await import('react');
  return {
    default: (props: {
      embedded?: boolean;
      canEdit?: boolean;
      initialPath?: string;
      linkedChunk?: { id?: string };
      actionsTarget?: HTMLElement | null;
      onCrumbsChange?: (crumbs: { label: string }[]) => void;
      onPagesChanged?: () => void;
    }) => {
      const { onCrumbsChange } = props;
      useEffect(() => {
        onCrumbsChange?.([{ label: 'Key Accounts' }, { label: 'carriers' }]);
      }, [onCrumbsChange]);
      return (
        <div
          data-testid="file-tree"
          data-can-edit={String(props.canEdit)}
          data-initial-path={props.initialPath ?? ''}
          data-linked={props.linkedChunk?.id ?? ''}
        >
          {props.embedded ? 'embedded' : 'page'}
          {props.actionsTarget
            ? createPortal(
                <button type="button">ADD FILE</button>,
                props.actionsTarget,
              )
            : null}
        </div>
      );
    },
  };
});
// The embedded chunk list of a source with no folder structure; its "open
// chunk" button reports position 2 like the real list does.
vi.mock('../Chunks', async () => {
  const { useEffect, useState } = await import('react');
  return {
    default: (props: {
      embedded?: boolean;
      canEdit?: boolean;
      documentId: string;
      onOpenChunkChange?: (position: number | 'unplaced' | null) => void;
      controllerRef?: { current: { closeChunk: () => boolean } | null };
    }) => {
      const [open, setOpen] = useState<false | 2 | 'unplaced'>(false);
      const { onOpenChunkChange, controllerRef } = props;
      useEffect(() => {
        onOpenChunkChange?.(open || null);
      }, [open, onOpenChunkChange]);
      if (controllerRef) {
        controllerRef.current = {
          closeChunk: () => {
            setOpen(false);
            return false;
          },
        };
      }
      return (
        <div
          data-testid="chunks"
          data-doc={props.documentId}
          data-can-edit={String(props.canEdit)}
        >
          {props.embedded ? 'embedded' : 'page'}
          <button type="button" onClick={() => setOpen(2)}>
            OPEN CHUNK
          </button>
          <button type="button" onClick={() => setOpen('unplaced')}>
            LOSE PLACE
          </button>
        </div>
      );
    },
  };
});
vi.mock('../WebsiteTree', async () => {
  const { createPortal } = await import('react-dom');
  const { useEffect } = await import('react');
  return {
    default: (props: {
      embedded?: boolean;
      canEdit?: boolean;
      graph?: boolean;
      docId: string;
      sourceName: string;
      hosts: string[];
      syncFrequency?: string;
      syncedAt?: string;
      initialPath?: string;
      linkedChunk?: { id?: string };
      actionsTarget?: HTMLElement | null;
      onCrumbsChange?: (crumbs: { label: string }[]) => void;
      changes?: {
        status: string | null;
        awaitChange: (
          label: string,
          startedAt: number,
          failure: string,
          options?: { taskId?: string | null },
        ) => Promise<unknown>;
      };
    }) => {
      const { onCrumbsChange } = props;
      useEffect(() => {
        onCrumbsChange?.([{ label: 'Key Accounts' }, { label: 'Deploying' }]);
      }, [onCrumbsChange]);
      return (
        <>
          {/* Stands in for a removal the list queued (task-r). */}
          <button
            type="button"
            onClick={() =>
              void props.changes?.awaitChange(
                'REMOVING',
                Date.now(),
                'removeFailed',
                { taskId: 'task-r' },
              )
            }
          >
            START REMOVE
          </button>
          <div
            data-testid="website-tree"
            data-can-edit={String(props.canEdit)}
            data-graph={String(props.graph)}
            data-doc={props.docId}
            data-hosts={props.hosts.join(',')}
            data-sync={`${props.syncFrequency ?? ''}|${props.syncedAt ?? ''}`}
            data-initial-path={props.initialPath ?? ''}
            data-linked={props.linkedChunk?.id ?? ''}
            data-status={props.changes?.status ?? ''}
          >
            {props.embedded ? 'embedded' : 'page'}
            {props.actionsTarget
              ? createPortal(
                  <button type="button">ADD PAGES</button>,
                  props.actionsTarget,
                )
              : null}
          </div>
        </>
      );
    },
  };
});
vi.mock('../ConnectorTree', () => ({
  default: (props: { canEdit?: boolean; canSync?: boolean }) => (
    <div
      data-testid="connector-tree"
      data-can-edit={String(props.canEdit)}
      data-can-sync={String(props.canSync)}
    />
  ),
}));

vi.mock('../../api/services/userService', () => ({
  default: {
    getSourceGraph: vi.fn(),
    getSourceGraphNodes: vi.fn(),
    getSourceGraphNode: vi.fn(),
    // A chunk's facts load behind the reader; failing leaves it as it is.
    getSourceGraphChunk: vi.fn(async () => ({ ok: false, status: 404 })),
  },
}));

import i18next from 'i18next';

import userService from '../../api/services/userService';
import GraphSourceView from './GraphSourceView';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const service = userService as unknown as {
  getSourceGraph: ReturnType<typeof vi.fn>;
  getSourceGraphNodes: ReturnType<typeof vi.fn>;
  getSourceGraphNode: ReturnType<typeof vi.fn>;
};

const ok = (body: unknown) => ({
  ok: true,
  status: 200,
  json: async () => body,
});
const failed = () => ({ ok: false, status: 400, json: async () => ({}) });

const OVERVIEW = {
  nodes: [
    { id: 'a', name: 'Anneke de Vries', type: 'Person', degree: 5 },
    { id: 'b', name: 'Bram', type: 'PERSON', degree: 3 },
    { id: 'n', name: 'Nordhaven', type: 'Company', degree: 9 },
  ],
  edges: [
    { source: 'a', target: 'n', type: 'manages' },
    { source: 'b', target: 'n', type: 'works_for' },
  ],
  stats: { nodes: 371, edges: 1172 },
};

const flush = async () => {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

describe('GraphSourceView', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    bus.events = [];
    bus.listeners.clear();
    dispatch.mockReset();
    service.getSourceGraph.mockReset();
    service.getSourceGraphNodes.mockReset();
    service.getSourceGraphNode.mockReset();
    service.getSourceGraph.mockResolvedValue(ok(OVERVIEW));
    service.getSourceGraphNodes.mockResolvedValue(
      ok({
        nodes: [
          {
            id: 'n',
            name: 'Nordhaven',
            type: 'Company',
            degree: 9,
            doc_freq: 4,
          },
        ],
        total: 1,
        page: 1,
        per_page: 25,
        types: [{ key: 'company', label: 'Company', count: 1 }],
      }),
    );
    service.getSourceGraphNode.mockResolvedValue(
      ok({
        node: {
          id: 'n',
          name: 'Nordhaven',
          type: 'Company',
          degree: 9,
          doc_freq: 4,
          relationships: [],
          chunks: [],
        },
      }),
    );
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    localStorage.removeItem('docsgpt-side-panel:graph-node');
  });

  const render = async (
    sourceType?: string,
    onBack = vi.fn(),
    isNested?: boolean,
    canEdit?: boolean,
    linkedChunk?: React.ComponentProps<typeof GraphSourceView>['linkedChunk'],
  ) => {
    await act(async () => {
      root.render(
        <GraphSourceView
          docId="doc"
          sourceName="Key Accounts"
          sourceType={sourceType}
          isNested={isNested}
          canEdit={canEdit}
          linkedChunk={linkedChunk}
          onBackToDocuments={onBack}
          headerAction={<button type="button">Test retrieval</button>}
          headerMenu={<button type="button">source menu</button>}
        />,
      );
    });
    await flush();
  };

  const buttonByText = (text: string) =>
    Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === text,
    );

  const openTab = async (label: string) => {
    const tab = Array.from(container.querySelectorAll('[role="tab"]')).find(
      (b) => b.textContent === label,
    ) as HTMLButtonElement;
    await act(async () => {
      tab.dispatchEvent(
        new MouseEvent('mousedown', { bubbles: true, button: 0 }),
      );
    });
    await flush();
  };

  // Bugs row 8: the app language's separators, not the browser's.
  it('formats the graph totals in the app language', async () => {
    const language = i18next.language;
    i18next.language = 'de';
    try {
      await render();
      expect(container.textContent).toContain(
        '371 entities · 1.172 relationships',
      );
    } finally {
      i18next.language = language;
    }
  });

  it('pluralises the graph totals by the raw counts', async () => {
    service.getSourceGraph.mockResolvedValue(
      ok({ ...OVERVIEW, stats: { nodes: 1, edges: 1 } }),
    );
    await render();
    expect(container.textContent).toContain('1 entity · 1 relationship');
  });

  it('says how many chunks the graph does not cover', async () => {
    service.getSourceGraph.mockResolvedValue(
      ok({ ...OVERVIEW, stats: { nodes: 1, edges: 1, not_extracted: 40 } }),
    );
    await render();
    expect(container.textContent).toContain('1 entity · 1 relationship');
    expect(container.querySelector('[role=note]')?.textContent).toContain(
      '40 not extracted',
    );
  });

  it('says a graph built before evidence was kept can be rebuilt to get it', async () => {
    service.getSourceGraph.mockResolvedValue(
      ok({
        ...OVERVIEW,
        stats: { nodes: 1, edges: 1, needs_evidence_rebuild: true },
      }),
    );
    await render();
    expect(container.textContent).toContain('1 entity · 1 relationship');
    expect(container.querySelector('[role=note]')?.textContent).toContain(
      'settings.sources.graphrag.view.rebuildForEvidence',
    );
  });

  it('says nothing of evidence when every fact has it', async () => {
    service.getSourceGraph.mockResolvedValue(
      ok({
        ...OVERVIEW,
        stats: { nodes: 1, edges: 1, needs_evidence_rebuild: false },
      }),
    );
    await render();
    expect(container.textContent).not.toContain('rebuildForEvidence');
  });

  it('leaves the count out when every chunk is extracted', async () => {
    service.getSourceGraph.mockResolvedValue(
      ok({ ...OVERVIEW, stats: { nodes: 1, edges: 1, not_extracted: 0 } }),
    );
    await render();
    expect(container.textContent).not.toContain('not extracted');
  });

  it("puts the source's menu last in the title row", async () => {
    await render();
    const menu = buttonByText('source menu')!;
    expect(menu.previousElementSibling?.textContent).toBe('Test retrieval');
    expect(menu.nextElementSibling).toBeNull();
  });

  it('heads the view with the whole graph totals and the kind badge', async () => {
    await render();
    const text = container.textContent ?? '';
    expect(text).toContain('Key Accounts');
    expect(text).toContain('settings.sources.graphrag.view.title');
    expect(text).toContain(
      `${(371).toLocaleString()} entities · ${(1172).toLocaleString()} relationships`,
    );
    expect(buttonByText('Test retrieval')).toBeDefined();
    expect(service.getSourceGraph).toHaveBeenCalledWith('doc', null, 100);
  });

  const crumbs = () =>
    Array.from(container.querySelectorAll('[data-slot="breadcrumb-item"]')).map(
      (el) => el.textContent,
    );

  it('crumbs: Sources › the source; the Files tab adds where the tree is', async () => {
    const onBack = vi.fn();
    await render(undefined, onBack);
    expect(crumbs()).toEqual(['settings.sources.label', 'Key Accounts']);
    expect(container.querySelector('.lucide-arrow-left')).toBeNull();

    await openTab('settings.sources.graphrag.view.tabs.files');
    expect(crumbs()).toEqual([
      'settings.sources.label',
      'Key Accounts',
      'carriers',
    ]);

    await openTab('settings.sources.graphrag.view.tabs.graph');
    expect(crumbs()).toEqual(['settings.sources.label', 'Key Accounts']);

    const sources = container.querySelector<HTMLButtonElement>(
      '[data-slot="breadcrumb-link"]',
    )!;
    await act(async () => sources.click());
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('builds the legend from one fold of the loaded types', async () => {
    await render();
    const legend = container.querySelector(
      '[aria-label="settings.sources.graphrag.view.typeFilter"]',
    )!;
    const items = Array.from(legend.querySelectorAll('button')).map(
      (b) => b.textContent,
    );
    // "Person" and "PERSON" fold into one group.
    expect(items).toEqual(['Person2', 'Company1']);
    // The group draws its own muted track (DESIGN.md ToggleGroup).
    expect(legend.className).toContain('bg-muted');
    expect(legend.parentElement!.className).not.toContain('bg-muted');
  });

  it('reads "Show top [50 | 100 | 250] by connections" at one size, the track holding only the group', async () => {
    await render();
    const limits = buttonByText('100')!.closest('[role="radiogroup"]')!;
    const track = limits;
    expect(track.className).toContain('bg-muted');
    expect(track.parentElement!.className).not.toContain('bg-muted');
    expect(track.textContent).not.toContain(
      'settings.sources.graphrag.view.showTop',
    );
    const label = Array.from(container.querySelectorAll('span')).find(
      (el) => el.textContent === 'settings.sources.graphrag.view.showTop',
    )!;
    expect(label.className).toContain('text-sm');
    expect(label.className).not.toContain('text-xs');
  });

  it('refetches the overview with the chosen size', async () => {
    await render();
    await act(async () => buttonByText('250')!.click());
    await flush();
    expect(service.getSourceGraph).toHaveBeenLastCalledWith('doc', null, 250);
  });

  it('shows the empty state for a graph with no entities', async () => {
    service.getSourceGraph.mockResolvedValue(
      ok({ nodes: [], edges: [], stats: { nodes: 0, edges: 0 } }),
    );
    await render();
    expect(container.textContent).toContain(
      'settings.sources.graphrag.view.empty',
    );
    expect(container.querySelector('[data-testid="force-graph"]')).toBeNull();
  });

  it('shows a retry when the overview fails', async () => {
    service.getSourceGraph.mockResolvedValueOnce(failed());
    await render();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'settings.sources.graphrag.view.loadFailed',
    );
    await act(async () => buttonByText('retry')!.click());
    await flush();
    expect(service.getSourceGraph).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('opens an entity from the table and keeps the panel width in the graph', async () => {
    await render();
    await openTab('settings.sources.graphrag.view.tabs.entities');
    expect(service.getSourceGraphNodes).toHaveBeenCalledWith(
      'doc',
      { q: undefined, type: undefined, page: 1, perPage: 25 },
      null,
    );
    const row = Array.from(container.querySelectorAll('tbody tr')).find((r) =>
      r.textContent?.includes('Nordhaven'),
    ) as HTMLTableRowElement;
    expect(row.textContent).toContain('Company');
    await act(async () => row.click());
    await flush();
    expect(service.getSourceGraphNode).toHaveBeenCalledWith('doc', 'n', null);

    // One frame, as on the Graph tab: the table and the side panel docked
    // beside it (border-l, expandable), the open entity's row marked.
    const openRow = Array.from(container.querySelectorAll('tbody tr')).find(
      (r) => r.textContent?.includes('Nordhaven'),
    ) as HTMLTableRowElement;
    expect(openRow.getAttribute('aria-current')).toBe('true');
    const frame = openRow.closest('[data-slot="card"]')!;
    expect(frame.getAttribute('data-variant')).toBe('subtle');
    expect(frame.className).toContain('h-[70svh]');
    expect(frame.className).toContain('relative');
    const dock = frame.querySelector('aside[data-slot="side-panel"]')!;
    expect(dock.className).toContain('border-l');
    expect(
      dock.querySelector('[aria-label="sidePanel.expand"]'),
    ).not.toBeNull();
    expect(dock.querySelector('h2')?.textContent).toBe('Nordhaven');
    expect(container.querySelector('[data-slot="table-container"]')).toBeNull();
    const close = dock.querySelector('button[aria-label="sidePanel.close"]')!;
    expect(close.getAttribute('data-size')).toBe('icon-sm');

    const edge = dock.querySelector('[aria-label="sidePanel.resize"]')!;
    await act(async () => {
      edge.dispatchEvent(
        new KeyboardEvent('keydown', { bubbles: true, key: 'ArrowRight' }),
      );
    });
    expect(dock.getAttribute('data-width')).toBe('464');

    await act(async () =>
      buttonByText('settings.sources.graphrag.view.showInGraph')!.click(),
    );
    await flush();
    const graphTab = Array.from(
      container.querySelectorAll('[role="tab"]'),
    ).find(
      (b) => b.textContent === 'settings.sources.graphrag.view.tabs.graph',
    )!;
    expect(graphTab.getAttribute('aria-selected')).toBe('true');
    // The Graph tab stays mounted while Entities changes their shared width.
    const graphDock = container.querySelector(
      '[role="tabpanel"][data-state="active"] aside',
    )!;
    expect(graphDock.querySelector('h2')?.textContent).toBe('Nordhaven');
    expect(graphDock.getAttribute('data-width')).toBe('464');
  });

  it('renders the embedded file view on the Files tab', async () => {
    await render();
    await openTab('settings.sources.graphrag.view.tabs.files');
    expect(
      container.querySelector('[data-testid="file-tree"]')?.textContent,
    ).toBe('embedded');
  });

  it('opens a cited chunk on the Files tab, until that tab is left', async () => {
    await render(undefined, vi.fn(), true, true, {
      id: 'c7',
      search: 'Nordhaven',
      path: 'carriers/nordhaven.md',
    });
    const tree = () => container.querySelector('[data-testid="file-tree"]');
    expect(tree()?.getAttribute('data-initial-path')).toBe(
      'carriers/nordhaven.md',
    );
    expect(tree()?.getAttribute('data-linked')).toBe('c7');

    await openTab('settings.sources.graphrag.view.tabs.graph');
    await openTab('settings.sources.graphrag.view.tabs.files');
    expect(tree()?.getAttribute('data-initial-path')).toBe('');
    expect(tree()?.getAttribute('data-linked')).toBe('');
  });

  it("puts the Files tab's action in the header, only on that tab", async () => {
    await render();
    const addFile = () =>
      Array.from(container.querySelectorAll('button')).find(
        (b) => b.textContent === 'ADD FILE',
      );
    expect(addFile()).toBeUndefined();
    await openTab('settings.sources.graphrag.view.tabs.files');
    const button = addFile();
    expect(button).toBeDefined();
    // It sits in the header, above the tab list, not inside the Files panel.
    const tabList = container.querySelector('[role="tablist"]')!;
    expect(
      button!.compareDocumentPosition(tabList) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      container.querySelector('[data-testid="file-tree"]')?.contains(button!),
    ).toBe(false);
    await openTab('settings.sources.graphrag.view.tabs.graph');
    expect(addFile()).toBeUndefined();
  });

  // A source with no directory structure (one uploaded file) shows its chunk
  // list, as the plain source view does.
  it('shows the embedded chunk list on the Files tab of a flat source', async () => {
    await render(undefined, vi.fn(), false);
    await openTab('settings.sources.graphrag.view.tabs.files');
    const chunks = container.querySelector('[data-testid="chunks"]');
    expect(chunks?.textContent).toContain('embedded');
    expect(chunks?.getAttribute('data-doc')).toBe('doc');
    expect(container.querySelector('[data-testid="file-tree"]')).toBeNull();
    expect(crumbs()).toEqual(['settings.sources.label', 'Key Accounts']);

    // An open chunk adds its crumb; the source crumb closes it.
    await act(async () => buttonByText('OPEN CHUNK')!.click());
    expect(crumbs()).toEqual([
      'settings.sources.label',
      'Key Accounts',
      'settings.sources.chunkCrumb',
    ]);
    const source = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[data-slot="breadcrumb-link"]',
      ),
    ).find((b) => b.textContent === 'Key Accounts')!;
    await act(async () => source.click());
    expect(crumbs()).toEqual(['settings.sources.label', 'Key Accounts']);

    // A saved chunk whose place is unknown keeps an unnumbered crumb, and the
    // source crumb still closes it.
    await act(async () => buttonByText('LOSE PLACE')!.click());
    expect(crumbs()).toEqual([
      'settings.sources.label',
      'Key Accounts',
      'settings.sources.chunkCrumbUnplaced',
    ]);
    const again = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[data-slot="breadcrumb-link"]',
      ),
    ).find((b) => b.textContent === 'Key Accounts')!;
    await act(async () => again.click());
    expect(crumbs()).toEqual(['settings.sources.label', 'Key Accounts']);
  });

  it('uses the connector tree for a connector source', async () => {
    await render('connector:file');
    await openTab('settings.sources.graphrag.view.tabs.files');
    expect(
      container.querySelector('[data-testid="connector-tree"]'),
    ).not.toBeNull();
  });

  // A synced source typed by its loader (S3) gets the connector tree too,
  // told whether it can sync: a removed connection's source has no Sync now.
  it('uses the connector tree for a loader-typed synced source, passing canSync', async () => {
    await act(async () => {
      root.render(
        <GraphSourceView
          docId="doc"
          sourceName="Key Accounts"
          sourceType="s3"
          synced
          canSync={false}
          onBackToDocuments={vi.fn()}
        />,
      );
    });
    await flush();
    await openTab('settings.sources.graphrag.view.tabs.files');
    expect(
      container
        .querySelector('[data-testid="connector-tree"]')
        ?.getAttribute('data-can-sync'),
    ).toBe('false');
  });

  const renderWebsite = async (
    props: Partial<React.ComponentProps<typeof GraphSourceView>> = {},
  ) => {
    await act(async () => {
      root.render(
        <GraphSourceView
          docId="doc"
          sourceName="Key Accounts"
          sourceType="website"
          // A scheduled website source is synced too: its pages still list.
          synced
          isNested
          website={{ hosts: ['docs.x.io'], pages: 2 }}
          syncFrequency="weekly"
          syncedAt="2026-10-20"
          onBackToDocuments={vi.fn()}
          headerAction={<button type="button">Test retrieval</button>}
          {...props}
        />,
      );
    });
    await flush();
  };

  it("lists a website source's pages on the Files tab", async () => {
    await renderWebsite({ canEdit: false });
    await openTab('settings.sources.graphrag.view.tabs.files');
    const tree = container.querySelector('[data-testid="website-tree"]');
    expect(tree?.textContent).toBe('embedded');
    expect(tree?.getAttribute('data-doc')).toBe('doc');
    expect(tree?.getAttribute('data-hosts')).toBe('docs.x.io');
    expect(tree?.getAttribute('data-sync')).toBe('weekly|2026-10-20');
    expect(tree?.getAttribute('data-can-edit')).toBe('false');
    // Its Add pages says new pages go through the graph's LLM extraction.
    expect(tree?.getAttribute('data-graph')).toBe('true');
    expect(
      container.querySelector('[data-testid="connector-tree"]'),
    ).toBeNull();
    expect(container.querySelector('[data-testid="file-tree"]')).toBeNull();
    expect(crumbs()).toEqual([
      'settings.sources.label',
      'Key Accounts',
      'Deploying',
    ]);
  });

  it("puts a website source's Add pages in the header", async () => {
    await renderWebsite();
    await openTab('settings.sources.graphrag.view.tabs.files');
    const add = buttonByText('ADD PAGES')!;
    expect(add).toBeDefined();
    expect(add.previousElementSibling).toBeNull();
    expect(add.parentElement?.previousElementSibling?.textContent).toBe(
      'Test retrieval',
    );
    expect(
      container.querySelector('[data-testid="website-tree"]')?.contains(add),
    ).toBe(false);
  });

  const files = 'settings.sources.graphrag.view.tabs.files';
  // The title row and byline, above the tabs.
  const header = () =>
    container.querySelector('[role="tablist"]')!.parentElement!
      .previousElementSibling as HTMLElement;
  const graph = 'settings.sources.graphrag.view.tabs.graph';

  it('reads the graph again once a page change finishes, and tells the host', async () => {
    const onPagesChanged = vi.fn();
    await renderWebsite({ onPagesChanged });
    await openTab(files);
    expect(service.getSourceGraph).toHaveBeenCalledTimes(1);
    await act(async () => buttonByText('START REMOVE')!.click());
    // The page list shows the change the view holds.
    expect(
      container
        .querySelector('[data-testid="website-tree"]')
        ?.getAttribute('data-status'),
    ).toBe('REMOVING');
    // A removal changes the graph without a build.
    await act(async () => emitTerminal('completed', 'task-r'));
    await flush();
    expect(service.getSourceGraph).toHaveBeenCalledTimes(2);
    expect(onPagesChanged).toHaveBeenCalledTimes(1);
  });

  it('waits for a sync the host started on the Graph tab, and says so there', async () => {
    const sync = { startedAt: Date.now(), taskId: 'task-s' };
    const onSyncSettled = vi.fn();
    const onPagesChanged = vi.fn();
    const onBusyChange = vi.fn();
    await renderWebsite({ sync, onSyncSettled, onPagesChanged, onBusyChange });
    // The Files tab's page list isn't mounted: the view waits itself.
    expect(container.querySelector('[data-testid="website-tree"]')).toBeNull();
    expect(header().textContent).toContain('settings.sources.website.syncing');
    expect(onBusyChange).toHaveBeenLastCalledWith(true);

    await act(async () => emitTerminal('completed', 'task-s'));
    await flush();
    expect(onSyncSettled).toHaveBeenCalledWith(sync);
    expect(onPagesChanged).toHaveBeenCalledTimes(1);
    expect(service.getSourceGraph).toHaveBeenCalledTimes(2);
    expect(header().textContent).not.toContain(
      'settings.sources.website.syncing',
    );
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it("keeps a page change's wait when the Files tab is left", async () => {
    const onPagesChanged = vi.fn();
    await renderWebsite({ onPagesChanged });
    await openTab(files);
    await act(async () => buttonByText('START REMOVE')!.click());
    await openTab(graph);
    expect(container.querySelector('[data-testid="website-tree"]')).toBeNull();
    expect(header().textContent).toContain('REMOVING');

    await act(async () => emitTerminal('completed', 'task-r'));
    await flush();
    expect(onPagesChanged).toHaveBeenCalledTimes(1);
    expect(service.getSourceGraph).toHaveBeenCalledTimes(2);
    expect(header().textContent).not.toContain('REMOVING');
  });

  it('shows the running change once, in the page list, on the Files tab', async () => {
    await renderWebsite({ sync: { startedAt: Date.now(), taskId: 'task-s' } });
    await openTab(files);
    expect(
      container
        .querySelector('[data-testid="website-tree"]')
        ?.getAttribute('data-status'),
    ).toBe('settings.sources.website.syncing');
    expect(header().textContent).not.toContain(
      'settings.sources.website.syncing',
    );
  });

  it("opens a cited chunk in a website source's page list", async () => {
    await renderWebsite({
      linkedChunk: { id: 'c7', search: 'Docker', path: 'Deploying/Docker.md' },
    });
    const tree = container.querySelector('[data-testid="website-tree"]');
    expect(tree?.getAttribute('data-initial-path')).toBe('Deploying/Docker.md');
    expect(tree?.getAttribute('data-linked')).toBe('c7');
  });

  const badge = () =>
    container.querySelector('[data-slot="badge"]')?.textContent ?? '';

  it('the header badge follows a graph build, and the totals reload when it ends', async () => {
    redux.builds = {};
    await render();
    expect(badge()).toBe('settings.sources.graphrag.view.title');

    redux.builds = {
      doc: { status: 'building', current: 2, total: 5, nodes: 0, edges: 0 },
      other: { status: 'building', current: 1, total: 2, nodes: 0, edges: 0 },
    };
    await render();
    expect(badge()).toBe('settings.sources.graphrag.view.title');
    expect(
      container.querySelector('[data-status-level=progress]')?.textContent,
    ).toBe('settings.sources.graphrag.buildingPct:40');
    expect(service.getSourceGraph).toHaveBeenCalledTimes(1);

    redux.builds = {
      doc: { status: 'building', current: 0, total: 0, nodes: 0, edges: 0 },
    };
    await render();
    expect(badge()).toBe('settings.sources.graphrag.view.title');
    expect(
      container.querySelector('[data-status-level=progress]')?.textContent,
    ).toBe('settings.sources.graphrag.building');

    service.getSourceGraph.mockResolvedValue(
      ok({ ...OVERVIEW, stats: { nodes: 380, edges: 1200 } }),
    );
    redux.builds = {
      doc: { status: 'completed', current: 5, total: 5, nodes: 9, edges: 3 },
    };
    await render();
    expect(badge()).toBe('settings.sources.graphrag.view.title');
    expect(service.getSourceGraph).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain('380 entities');

    // Another source's build leaves this view alone.
    redux.builds = {
      other: { status: 'building', current: 1, total: 2, nodes: 0, edges: 0 },
    };
    await render();
    expect(badge()).toBe('settings.sources.graphrag.view.title');
    redux.builds = {};
  });

  it("opens a chunk's file on the Files tab from the chunk drawer", async () => {
    service.getSourceGraphNode.mockResolvedValue(
      ok({
        node: {
          id: 'n',
          name: 'Nordhaven',
          type: 'Company',
          degree: 9,
          relationships: [],
          chunks: [
            {
              chunk_id: 'c1',
              text: 'Nordhaven runs the lane.',
              metadata: { source: 'briefs/Nordhaven.md' },
            },
          ],
        },
      }),
    );
    await render();
    await openTab('settings.sources.graphrag.view.tabs.entities');
    const row = Array.from(container.querySelectorAll('tbody tr')).find((r) =>
      r.textContent?.includes('Nordhaven'),
    ) as HTMLTableRowElement;
    await act(async () => row.click());
    await flush();
    const tile = Array.from(
      container.querySelectorAll('button[data-slot="card"]'),
    ).find((b) =>
      b.textContent?.includes('Nordhaven runs the lane.'),
    ) as HTMLButtonElement;
    await act(async () => tile.click());
    const openInFiles = Array.from(
      document.body.querySelectorAll('button'),
    ).find(
      (b) => b.textContent === 'settings.sources.graphrag.view.openInFiles',
    )!;
    await act(async () => openInFiles.click());
    await flush();

    const filesTab = Array.from(
      container.querySelectorAll('[role="tab"]'),
    ).find(
      (b) => b.textContent === 'settings.sources.graphrag.view.tabs.files',
    )!;
    expect(filesTab.getAttribute('aria-selected')).toBe('true');
    expect(
      container
        .querySelector('[data-testid="file-tree"]')
        ?.getAttribute('data-initial-path'),
    ).toBe('briefs/Nordhaven.md');

    // The request is one-off: a later visit opens the tree at its root.
    await openTab('settings.sources.graphrag.view.tabs.entities');
    await openTab('settings.sources.graphrag.view.tabs.files');
    expect(
      container
        .querySelector('[data-testid="file-tree"]')
        ?.getAttribute('data-initial-path'),
    ).toBe('');
  });

  it('passes canEdit to every Files view', async () => {
    const canEditOf = (testId: string) =>
      container
        .querySelector(`[data-testid="${testId}"]`)
        ?.getAttribute('data-can-edit');
    await render(undefined, vi.fn(), true, false);
    await openTab('settings.sources.graphrag.view.tabs.files');
    expect(canEditOf('file-tree')).toBe('false');
    await render('connector:file', vi.fn(), true, false);
    expect(canEditOf('connector-tree')).toBe('false');
    await render(undefined, vi.fn(), false, false);
    expect(canEditOf('chunks')).toBe('false');
    await render(undefined, vi.fn(), false, true);
    expect(canEditOf('chunks')).toBe('true');
  });

  const openEntityChunk = async () => {
    service.getSourceGraphNode.mockResolvedValue(
      ok({
        node: {
          id: 'n',
          name: 'Nordhaven',
          type: 'Company',
          degree: 9,
          relationships: [],
          chunks: [
            {
              chunk_id: 'c1',
              text: 'Nordhaven runs the lane.',
              metadata: { source: 'briefs/Nordhaven.md' },
            },
          ],
        },
      }),
    );
    await openTab('settings.sources.graphrag.view.tabs.entities');
    const row = Array.from(container.querySelectorAll('tbody tr')).find((r) =>
      r.textContent?.includes('Nordhaven'),
    ) as HTMLTableRowElement;
    await act(async () => row.click());
    await flush();
    const tile = Array.from(
      container.querySelectorAll('button[data-slot="card"]'),
    ).find((b) =>
      b.textContent?.includes('Nordhaven runs the lane.'),
    ) as HTMLButtonElement;
    await act(async () => tile.click());
  };

  // The chunk reader is the side panel's second level, beside the table.
  const drawerButtons = () =>
    Array.from(
      document.body.querySelectorAll('[data-slot="panel-footer"] button'),
    ).map((b) => b.textContent);

  it("a read-only graph's chunk reader has Open in Files but no Edit", async () => {
    await render(undefined, vi.fn(), true, false);
    await openEntityChunk();
    expect(drawerButtons()).toContain(
      'settings.sources.graphrag.view.openInFiles',
    );
    expect(drawerButtons()).not.toContain('modals.chunk.edit');
  });

  it("an editor's graph chunk reader keeps Edit", async () => {
    await render(undefined, vi.fn(), true, true);
    await openEntityChunk();
    expect(drawerButtons()).toContain('modals.chunk.edit');
  });

  it('a new entity filter fetches page 1 once, not the old page first', async () => {
    service.getSourceGraphNodes.mockImplementation(async () =>
      ok({
        nodes: [{ id: 'n', name: 'Nordhaven', type: 'Company', degree: 9 }],
        total: 60,
        types: [{ type: 'Company', count: 60 }],
      }),
    );
    await render();
    await openTab('settings.sources.graphrag.view.tabs.entities');
    const next = container.querySelector<HTMLButtonElement>(
      'button[aria-label="pagination.nextPage"]',
    )!;
    await act(async () => next.click());
    await flush();
    expect(service.getSourceGraphNodes.mock.lastCall![1].page).toBe(2);
    service.getSourceGraphNodes.mockClear();

    const search = container.querySelector<HTMLInputElement>(
      '[role="tabpanel"][data-state="active"] input',
    )!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setter.call(search, 'nord');
      search.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await flush();
    const pages = service.getSourceGraphNodes.mock.calls.map(
      (call) => call[1].page,
    );
    expect(pages).toEqual([1]);
  });
});
