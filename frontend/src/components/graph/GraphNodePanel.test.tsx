import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    // "key:count", then any other params: "key:20 {"formatted":"20"}".
    t: (key: string, opts?: Record<string, unknown>) => {
      if (!opts || !('count' in opts)) return key;
      const { count, ...rest } = opts;
      return Object.keys(rest).length
        ? `${key}:${count} ${JSON.stringify(rest)}`
        : `${key}:${count}`;
    },
  }),
}));

const dispatch = vi.fn();
vi.mock('react-redux', () => ({
  useSelector: () => 'tok',
  useDispatch: () => dispatch,
}));

vi.mock('../../api/services/userService', () => ({
  default: { updateChunk: vi.fn(), getSourceGraphChunk: vi.fn() },
}));

import i18next from 'i18next';

import userService from '../../api/services/userService';
import { foldGraphTypes, type GraphNodeDetail } from '../graphViewUtils';
import { SidePanel } from '../ui/side-panel';
import GraphNodePanel, { RELATIONSHIP_PREVIEW } from './GraphNodePanel';

const { updateChunk, getSourceGraphChunk } = userService as unknown as {
  updateChunk: ReturnType<typeof vi.fn>;
  getSourceGraphChunk: ReturnType<typeof vi.fn>;
};

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const fold = foldGraphTypes([
  { type: 'Company' },
  { type: 'Company' },
  { type: 'Person' },
  { type: 'Lane' },
]);

const DETAIL: GraphNodeDetail = {
  id: 'nord',
  name: 'Nordhaven Logistics B.V.',
  type: 'Company',
  description: 'Dutch road haulier based in Schiedam.',
  degree: 55,
  doc_freq: 20,
  relationships: [
    {
      id: 'anneke',
      name: 'Anneke de Vries',
      type: 'Person',
      degree: 40,
      edge_type: 'MANAGES',
      direction: 'in',
    },
    {
      id: 'anneke',
      name: 'Anneke de Vries',
      type: 'Person',
      degree: 40,
      edge_type: 'manages',
      direction: 'out',
    },
    {
      id: 'anneke',
      name: 'Anneke de Vries',
      type: 'Person',
      degree: 40,
      edge_type: 'CARRIER_MANAGER_FOR',
      direction: 'in',
    },
    {
      id: 'duisport',
      name: 'Duisport',
      type: 'Port',
      degree: 12,
      edge_type: null,
      direction: 'out',
    },
  ],
  chunks: [
    {
      chunk_id: 'c1',
      text: 'Carrier profile — Nordhaven Logistics B.V.',
      metadata: { source: 'inputs/local/Carrier_profile_Nordhaven.docx' },
    },
  ],
};

describe('GraphNodePanel', () => {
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
    document.body.innerHTML = '';
    updateChunk.mockReset();
    getSourceGraphChunk.mockReset();
    dispatch.mockReset();
  });

  beforeEach(() => {
    // A tile's facts load behind it; by default the fetch fails, which the
    // reader says under the chunk.
    getSourceGraphChunk.mockResolvedValue({ ok: false, status: 404 });
  });

  const render = async (
    props: Partial<React.ComponentProps<typeof GraphNodePanel>> = {},
  ) => {
    const handlers = {
      onClose: vi.fn(),
      onSelectNode: vi.fn(),
      onRetry: vi.fn(),
      onOpenInFiles: vi.fn(),
      onChunkSaved: vi.fn(),
    };
    await act(async () => {
      const { onClose, ...panelHandlers } = handlers;
      root.render(
        <SidePanel
          variant="docked"
          surface="graph-node"
          open
          onOpenChange={(open) => !open && onClose()}
        >
          <GraphNodePanel
            docId="doc"
            node={{ id: 'nord', name: 'Nordhaven', type: 'Company' }}
            detail={DETAIL}
            status="ready"
            fold={fold}
            {...panelHandlers}
            {...props}
          />
        </SidePanel>,
      );
    });
    return handlers;
  };

  const relationshipButtons = () =>
    Array.from(
      container.querySelectorAll('ul button[data-relationship-select]'),
    );
  const rowOf = (button: Element) => button.closest('li')!;

  it('shows the facts, one row per neighbour and the chunk file', async () => {
    await render();
    const text = container.textContent ?? '';
    expect(
      container.querySelector('[data-slot="panel-header"] h2')?.textContent,
    ).toBe('Nordhaven Logistics B.V.');
    expect(text).toContain('55');
    expect(text).toContain('settings.sources.graphrag.view.chunkCount:20');

    const rows = relationshipButtons().map(rowOf);
    expect(rows).toHaveLength(2);
    // The busiest neighbour first; several edges read as a link count.
    expect(rows[0].textContent).toContain('Anneke de Vries');
    expect(rows[0].textContent).toContain(
      'settings.sources.graphrag.view.linkCount:3',
    );
    // No label on the edge: the "related to" fallback.
    expect(rows[1].textContent).toContain('Duisport');
    expect(rows[1].textContent).toContain(
      'settings.sources.graphrag.view.relatedTo',
    );

    expect(text).toContain('Carrier profile — Nordhaven Logistics B.V.');
    expect(text).toContain('Carrier_profile_Nordhaven.docx');
    expect(text).not.toContain('inputs/local');
  });

  it('closes from the side panel X', async () => {
    const { onClose } = await render();
    await act(async () => {
      (
        container.querySelector(
          'button[aria-label="sidePanel.close"]',
        ) as HTMLButtonElement
      ).click();
    });
    expect(onClose).toHaveBeenCalled();
  });

  it('selects the neighbour a row points at', async () => {
    const { onSelectNode } = await render();
    await act(async () => {
      (relationshipButtons()[1] as HTMLButtonElement).click();
    });
    expect(onSelectNode).toHaveBeenCalledWith({
      id: 'duisport',
      name: 'Duisport',
      type: 'Port',
    });
  });

  it('shows the first rows and a Show all toggle for a busy node', async () => {
    const relationships = Array.from({ length: 15 }, (_, i) => ({
      id: `n${i}`,
      name: `Neighbour ${i}`,
      type: 'Person',
      degree: 30 - i,
      edge_type: 'knows',
    }));
    await render({ detail: { ...DETAIL, relationships } });
    expect(relationshipButtons()).toHaveLength(RELATIONSHIP_PREVIEW);
    const toggle = Array.from(container.querySelectorAll('button')).find(
      (b) =>
        b.textContent ===
        'settings.sources.graphrag.view.showAll:15 {"formatted":"15"}',
    )!;
    await act(async () => toggle.click());
    expect(relationshipButtons()).toHaveLength(15);
  });

  const relationshipsHeader = () =>
    Array.from(container.querySelectorAll('h4')).find((h) =>
      h.textContent?.startsWith('settings.sources.graphrag.view.relationships'),
    )!;
  const cappedNote = () =>
    Array.from(container.querySelectorAll('p')).find((p) =>
      p.textContent?.startsWith(
        'settings.sources.graphrag.view.relationshipsCapped',
      ),
    );

  // Bugs row 10: the backend caps the list; the header counts every edge and
  // a note says the list is partial.
  it('heads a capped list with the true total and says what it shows', async () => {
    await render({ detail: { ...DETAIL, relationships_total: 1204 } });
    expect(relationshipsHeader().textContent).toContain('1,204');
    const note = cappedNote();
    expect(note?.textContent).toBe(
      'settings.sources.graphrag.view.relationshipsCapped:1204 {"shown":"4","total":"1,204"}',
    );
    expect(note?.className).toContain('text-xs');
    expect(note?.className).toContain('text-muted-foreground');
  });

  it('adds no note when every relationship came back', async () => {
    await render({ detail: { ...DETAIL, relationships_total: 4 } });
    expect(relationshipsHeader().textContent).toContain('4');
    expect(cappedNote()).toBeUndefined();
  });

  it('counts the neighbour rows when the API sends no total', async () => {
    await render();
    expect(relationshipsHeader().textContent).toMatch(/2$/);
    expect(cappedNote()).toBeUndefined();
  });

  // Bugs row 8: counts in the app language, not the browser's.
  it('formats its counts in the app language', async () => {
    const language = i18next.language;
    i18next.language = 'de';
    try {
      await render({
        detail: { ...DETAIL, degree: 1234, doc_freq: 5678 },
      });
      const text = container.textContent ?? '';
      expect(text).toContain('1.234');
      expect(text).toContain(
        'settings.sources.graphrag.view.chunkCount:5678 {"formatted":"5.678"}',
      );
    } finally {
      i18next.language = language;
    }
  });

  it('offers Show more only for a long description', async () => {
    await render();
    expect(container.textContent).not.toContain(
      'settings.sources.graphrag.view.showMore',
    );
    await render({
      detail: { ...DETAIL, description: 'Long. '.repeat(60) },
    });
    expect(container.textContent).toContain(
      'settings.sources.graphrag.view.showMore',
    );
  });

  it('shows the known name while loading, and Retry on failure', async () => {
    await render({ detail: null, status: 'loading' });
    expect(
      container.querySelector('[data-slot="panel-header"] h2')?.textContent,
    ).toBe('Nordhaven');
    expect(container.querySelector('[aria-busy="true"]')).not.toBeNull();

    const { onRetry } = await render({ detail: null, status: 'error' });
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'settings.sources.graphrag.view.nodeLoadFailed',
    );
    const retry = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    )!;
    await act(async () => retry.click());
    expect(onRetry).toHaveBeenCalled();
  });

  const CHUNK_DETAIL: GraphNodeDetail = {
    ...DETAIL,
    chunks: [
      {
        chunk_id: 'c1',
        text: '# Account brief\n\nNordhaven Logistics B.V. hauls the Rotterdam lane.',
        metadata: {
          source: 'inputs/local/Account_brief.md',
          title: 'Account_brief.md',
          token_count: 1234,
        },
      },
    ],
  };

  const bodyButton = (text: string) =>
    [...document.body.querySelectorAll('button')].find(
      (b) => b.textContent === text,
    ) as HTMLButtonElement | undefined;

  const openTile = async () => {
    const tile = container.querySelector(
      '[data-slot="card"]',
    ) as HTMLButtonElement;
    expect(tile.tagName).toBe('BUTTON');
    await act(async () => tile.click());
  };

  const typeDraft = async (value: string) => {
    const field = document.body.querySelector('textarea')!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLTextAreaElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setter.call(field, value);
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };

  it('previews a tile without markdown markers', async () => {
    await render({ detail: CHUNK_DETAIL });
    const tile = container.querySelector('[data-slot="card"]')!;
    expect(tile.textContent).toContain(
      'Account brief · Nordhaven Logistics B.V. hauls the Rotterdam lane.',
    );
    expect(tile.textContent).not.toContain('#');
  });

  it('opens a tile in the panel, with Back and the entity name marked', async () => {
    await render({ detail: CHUNK_DETAIL });
    await openTile();
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
    const dialog = container.querySelector('[data-slot="side-panel"]')!;
    expect(
      dialog.querySelector('[aria-label="sidePanel.back"]'),
    ).not.toBeNull();
    expect(dialog.querySelector('h2')?.textContent).toBe('Account brief');
    expect(dialog.textContent).toContain(
      'settings.sources.graphrag.view.chunkMeta',
    );
    // The body renders the heading and marks the entity's name.
    const rendered = [...dialog.querySelectorAll('h1, h2, h3')].filter(
      (h) => h.textContent === 'Account brief',
    );
    expect(rendered).toHaveLength(2);
    expect(dialog.textContent).not.toContain('# Account brief');
    expect(dialog.querySelector('mark')?.textContent).toBe(
      'Nordhaven Logistics B.V.',
    );
  });

  it("says a tile's facts could not load, with a Retry that lists them", async () => {
    getSourceGraphChunk.mockRejectedValue(new Error('offline'));
    await render({ detail: CHUNK_DETAIL });
    await openTile();
    const dialog = container.querySelector('[data-slot="side-panel"]')!;
    // The tile's chunk still reads; only its facts are missing.
    expect(dialog.querySelector('mark')?.textContent).toBe(
      'Nordhaven Logistics B.V.',
    );
    const failed = dialog.querySelector(
      '[data-slot="empty-state"][data-tone="destructive"]',
    )!;
    expect(failed.textContent).toContain(
      'settings.sources.graphrag.view.chunkFactsLoadFailed',
    );

    getSourceGraphChunk.mockResolvedValue({
      ok: true,
      json: async () => ({
        chunk: CHUNK_DETAIL.chunks![0],
        facts: [
          {
            id: 'e2',
            source: 'Meridian Freight Group',
            target: 'Nordhaven Logistics B.V.',
            type: 'primary_freight_provider',
            weight: 9,
            source_node_id: 'meridian',
            target_node_id: 'nord',
          },
        ],
      }),
    });
    const retry = [...failed.querySelectorAll('button')].find(
      (b) => b.textContent === 'retry',
    )!;
    await act(async () => retry.click());
    expect(dialog.querySelector('[data-slot="empty-state"]')).toBeNull();
    expect(dialog.textContent).toContain(
      'primary freight provider ← Meridian Freight Group',
    );
  });

  it('opens the file on the Files tab and goes back to the node', async () => {
    const { onOpenInFiles, onClose } = await render({ detail: CHUNK_DETAIL });
    await openTile();
    await act(async () =>
      bodyButton('settings.sources.graphrag.view.openInFiles')!.click(),
    );
    expect(onOpenInFiles).toHaveBeenCalledWith('inputs/local/Account_brief.md');
    expect(container.querySelector('[aria-label="sidePanel.back"]')).toBeNull();
    // The node stays selected.
    expect(onClose).not.toHaveBeenCalled();
  });

  it('edits a chunk in the edit drawer, saves and refetches', async () => {
    updateChunk.mockResolvedValue({ ok: true, status: 200 });
    const { onChunkSaved } = await render({ detail: CHUNK_DETAIL });
    await openTile();
    await act(async () => bodyButton('modals.chunk.edit')!.click());
    expect(document.body.textContent).toContain(
      'settings.sources.graphrag.view.editChunk',
    );
    await typeDraft('# Account brief\n\nUpdated.');
    await act(async () => bodyButton('modals.chunk.save')!.click());
    expect(updateChunk).toHaveBeenCalledWith(
      {
        id: 'doc',
        chunk_id: 'c1',
        text: '# Account brief\n\nUpdated.',
        metadata: { title: 'Account_brief.md' },
      },
      'tok',
    );
    expect(onChunkSaved).toHaveBeenCalled();
    expect(dispatch).toHaveBeenCalledWith(
      expect.objectContaining({
        payload: expect.objectContaining({ variant: 'success' }),
      }),
    );
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
    // Back on the node.
    expect(container.querySelector('[aria-label="sidePanel.back"]')).toBeNull();
  });

  it('keeps the edit drawer open with an alert when the save fails', async () => {
    updateChunk.mockResolvedValue({ ok: false, status: 500 });
    const { onChunkSaved } = await render({ detail: CHUNK_DETAIL });
    await openTile();
    await act(async () => bodyButton('modals.chunk.edit')!.click());
    await typeDraft('Changed');
    await act(async () => bodyButton('modals.chunk.save')!.click());
    const dialog = document.body.querySelector('[role="dialog"]')!;
    expect(dialog.querySelector('[role="alert"]')?.textContent).toBe(
      'settings.sources.chunkErrors.save',
    );
    expect(document.body.querySelector('textarea')?.value).toBe('Changed');
    expect(onChunkSaved).not.toHaveBeenCalled();
  });

  it('says the source is busy when a page change holds it', async () => {
    updateChunk.mockResolvedValue({
      ok: false,
      status: 409,
      json: async () => ({ error: 'busy', code: 'source_busy' }),
    });
    await render({ detail: CHUNK_DETAIL });
    await openTile();
    await act(async () => bodyButton('modals.chunk.edit')!.click());
    await typeDraft('Changed');
    await act(async () => bodyButton('modals.chunk.save')!.click());
    const dialog = document.body.querySelector('[role="dialog"]')!;
    expect(dialog.querySelector('[role="alert"]')?.textContent).toBe(
      'settings.sources.chunkErrors.busy',
    );
  });

  it('falls back to the overview links when the detail has no relationships', async () => {
    const overview = {
      nodes: [
        {
          id: 'nord',
          name: 'Nordhaven Logistics B.V.',
          type: 'Company',
          degree: 2,
        },
        { id: 'duisport', name: 'Duisport', type: 'Port', degree: 7 },
        { id: 'marta', name: 'Marta Keller', type: 'Person', degree: 3 },
        { id: 'far', name: 'Far away', type: 'Port', degree: 1 },
      ],
      links: [
        { source: 'nord', target: 'duisport', type: 'SHIPS_VIA' },
        { source: 'marta', target: 'nord', type: 'manages' },
        { source: 'marta', target: 'far', type: 'visits' },
      ],
    };
    await render({
      detail: { ...DETAIL, relationships: undefined },
      overview,
    });
    const rows = relationshipButtons();
    expect(rows.map((row) => rowOf(row).textContent)).toEqual([
      'Duisportships via',
      'Marta Kellermanages',
    ]);
    // The overview knows no edges: nothing to open under a row.
    expect(
      container.querySelector(
        'button[aria-label="settings.sources.graphrag.view.showEvidence"]',
      ),
    ).toBeNull();
    expect(container.textContent).not.toContain(
      'settings.sources.graphrag.view.noRelationships',
    );

    await render({ detail: { ...DETAIL, relationships: undefined } });
    expect(container.textContent).toContain(
      'settings.sources.graphrag.view.noRelationships',
    );
  });
  const EVIDENCE_DETAIL: GraphNodeDetail = {
    ...DETAIL,
    doc_freq: 21,
    documents_total: 6,
    chunks_total: 21,
    not_extracted: 12,
    relationships: [
      {
        id: 'meridian',
        name: 'Meridian Freight Group',
        type: 'Company',
        degree: 60,
        edge_type: 'customer_of',
        direction: 'out',
        edge_id: 'e1',
        edge_weight: 6,
        edge_description: 'A customer under performance review.',
        citations: [
          {
            chunk_id: 'c9',
            quote: null,
            document_title: 'Network performance review, May 2026',
          },
        ],
      },
      {
        id: 'meridian',
        name: 'Meridian Freight Group',
        type: 'Company',
        degree: 60,
        edge_type: 'PRIMARY_FREIGHT_PROVIDER',
        direction: 'in',
        edge_id: 'e2',
        edge_weight: 9,
        edge_description: 'Primary freight provider since 2023.',
        citations: [
          {
            chunk_id: 'c7',
            quote: 'Primary freight provider: Meridian Freight Group',
            document_title: 'Account brief',
            location: '§ Overview',
          },
          {
            chunk_id: 'c8',
            quote: 'Meridian has carried the account since 2023.',
            document_title: 'QBR notes',
          },
        ],
      },
      {
        id: 'baltic',
        name: 'Baltic Star',
        type: 'Company',
        degree: 10,
        edge_type: 'uses_shipping',
        direction: 'out',
        edge_id: 'e3',
        edge_weight: 8,
      },
    ],
    chunks: [
      {
        chunk_id: 'c1',
        text: 'Quarterly business review',
        metadata: { source: 'inputs/QBR_notes.docx' },
        document_title: 'QBR notes — Halvorsen Retail AS',
        location: '§ Attendees',
      },
    ],
  };

  it('sums a neighbour up as its links and strongest weight', async () => {
    await render({ detail: EVIDENCE_DETAIL });
    const [meridian, baltic] = relationshipButtons().map(rowOf);
    expect(meridian.textContent).toContain(
      'settings.sources.graphrag.view.linkCount:2',
    );
    expect(meridian.textContent).toContain(
      'settings.sources.graphrag.view.strongest',
    );
    expect(baltic.textContent).toContain('uses shipping · ');
    expect(baltic.textContent).toContain(
      'settings.sources.graphrag.view.weight',
    );
  });

  it('opens a neighbour into its edges, strongest first, with quotes and citations', async () => {
    await render({ detail: EVIDENCE_DETAIL });
    const toggle = container.querySelector(
      'button[aria-label="settings.sources.graphrag.view.showEvidence"]',
    ) as HTMLButtonElement;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    await act(async () => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    const panel = document.getElementById(
      toggle.getAttribute('aria-controls')!,
    )!;
    const text = panel.textContent ?? '';
    // The stronger edge first, read from this entity's side.
    expect(text.indexOf('← primary freight provider')).toBeLessThan(
      text.indexOf('customer of →'),
    );
    expect(text).toContain('Primary freight provider since 2023.');
    expect(panel.querySelector('blockquote')?.textContent).toBe(
      'settings.sources.graphrag.view.quote',
    );
    expect(text).toContain('Account brief · § Overview');
    // The second citation waits behind "+1 more".
    expect(text).not.toContain('QBR notes');
    expect(text).toContain('settings.sources.graphrag.view.moreCitations:1');
    // An edge with no quote keeps its citation and says why.
    expect(text).toContain('Network performance review, May 2026');
    expect(text).toContain('settings.sources.graphrag.view.noQuote');
  });

  it('opens a citation in the chunk reader with its quote marked and its facts', async () => {
    getSourceGraphChunk.mockResolvedValue({
      ok: true,
      json: async () => ({
        chunk: {
          chunk_id: 'c7',
          text: 'Primary freight provider: Meridian Freight Group, since 2023.',
          metadata: {},
          document_title: 'Account brief',
          location: '§ Overview',
        },
        facts: [
          {
            id: 'e2',
            source: 'Meridian Freight Group',
            target: 'Nordhaven Logistics B.V.',
            type: 'primary_freight_provider',
            weight: 9,
            source_node_id: 'meridian',
            target_node_id: 'nord',
          },
        ],
      }),
    });
    await render({ detail: EVIDENCE_DETAIL });
    await act(async () =>
      (
        container.querySelector(
          'button[aria-label="settings.sources.graphrag.view.showEvidence"]',
        ) as HTMLButtonElement
      ).click(),
    );
    await act(async () => bodyButton('Account brief · § Overview')!.click());
    expect(getSourceGraphChunk).toHaveBeenCalledWith('doc', 'c7', 'tok');
    const dialog = container.querySelector('[data-slot="side-panel"]')!;
    expect(dialog.querySelector('h2')?.textContent).toBe('Account brief');
    expect(dialog.querySelector('mark')?.textContent).toBe(
      'Primary freight provider: Meridian Freight Group',
    );
    expect(dialog.textContent).toContain(
      'settings.sources.graphrag.view.chunkFacts',
    );
    expect(dialog.textContent).toContain(
      'primary freight provider ← Meridian Freight Group',
    );
  });

  const openCitationOver = async (text: string) => {
    getSourceGraphChunk.mockResolvedValue({
      ok: true,
      json: async () => ({
        chunk: { chunk_id: 'c7', text, metadata: {} },
        facts: [],
      }),
    });
    await render({ detail: EVIDENCE_DETAIL });
    await act(async () =>
      (
        container.querySelector(
          'button[aria-label="settings.sources.graphrag.view.showEvidence"]',
        ) as HTMLButtonElement
      ).click(),
    );
    await act(async () => bodyButton('Account brief · § Overview')!.click());
    const dialog = container.querySelector('[data-slot="side-panel"]')!;
    return [...dialog.querySelectorAll('mark')].map((m) => m.textContent);
  };

  it('marks a citation quote the chunk breaks over lines and formats', async () => {
    const marks = await openCitationOver(
      'Primary freight\nprovider: **Meridian Freight Group**, since 2023.',
    );
    expect(marks.join('')).toBe(
      'Primary freight\nprovider: Meridian Freight Group',
    );
  });

  it("marks the entity's name when the chunk no longer holds the quote", async () => {
    const marks = await openCitationOver(
      'Meridian now hauls for Nordhaven Logistics B.V. on the Rotterdam lane.',
    );
    expect(marks).toEqual(['Nordhaven Logistics B.V.']);
  });

  it('names chunk tiles by document, counts every chunk and says what is not extracted', async () => {
    await render({ detail: EVIDENCE_DETAIL });
    const text = container.textContent ?? '';
    expect(text).toContain(
      'settings.sources.graphrag.view.mentionedInDocuments',
    );
    const tile = container.querySelector('[data-slot="card"]')!;
    expect(tile.textContent).toContain(
      'QBR notes — Halvorsen Retail AS · § Attendees',
    );
    expect(tile.textContent).not.toContain('QBR_notes.docx');
    const header = Array.from(container.querySelectorAll('h4')).find((h) =>
      h.textContent?.startsWith('settings.sources.graphrag.view.sourceChunks'),
    )!;
    expect(header.textContent).toMatch(/21$/);
    expect(text).toContain(
      'settings.sources.graphrag.view.chunksCapped:21 {"shown":"1","total":"21"}',
    );
    expect(text).toContain(
      'settings.sources.graphrag.view.mayHaveMore:12 {"formatted":"12"}',
    );
  });
  it('names a citation whose document has no title with its own word', async () => {
    const [first, ...rest] = EVIDENCE_DETAIL.relationships!;
    await render({
      detail: {
        ...EVIDENCE_DETAIL,
        relationships: [
          {
            ...first,
            citations: [{ chunk_id: 'c9', quote: null, document_title: null }],
          },
          ...rest,
        ],
      },
    });
    await act(async () =>
      (
        container.querySelector(
          'button[aria-label="settings.sources.graphrag.view.showEvidence"]',
        ) as HTMLButtonElement
      ).click(),
    );
    expect(bodyButton('settings.sources.graphrag.view.chunk')).toBeDefined();
    expect(container.textContent).not.toContain('Untitled');
  });

  it('comes back from a citation to the relationship, lists, scroll and button it left', async () => {
    const extra = Array.from({ length: RELATIONSHIP_PREVIEW + 1 }, (_, i) => ({
      id: `n${i}`,
      name: `Neighbour ${i}`,
      type: 'Company',
      degree: 1,
      edge_type: 'knows',
      direction: 'out' as const,
    }));
    await render({
      detail: {
        ...EVIDENCE_DETAIL,
        relationships: [...EVIDENCE_DETAIL.relationships!, ...extra],
      },
    });
    const startsWith = (prefix: string) =>
      [...container.querySelectorAll('button')].find((b) =>
        b.textContent?.startsWith(prefix),
      )!;
    await act(async () =>
      startsWith('settings.sources.graphrag.view.showAll').click(),
    );
    const toggle = () =>
      container.querySelector('button[aria-controls]') as HTMLButtonElement;
    await act(async () => toggle().click());
    await act(async () =>
      startsWith('settings.sources.graphrag.view.moreCitations').click(),
    );
    expect(container.textContent).toContain('QBR notes');
    // jsdom keeps no scroll offset; give the body one.
    const body = container.querySelector(
      '[data-slot="panel-body"]',
    ) as HTMLElement;
    let offset = 240;
    Object.defineProperty(body, 'scrollTop', {
      configurable: true,
      get: () => offset,
      set: (value: number) => {
        offset = value;
      },
    });
    const cite = bodyButton('Account brief · § Overview')!;
    cite.focus();
    await act(async () => cite.click());
    expect(
      container.querySelector('[aria-label="sidePanel.back"]'),
    ).not.toBeNull();
    offset = 0;

    await act(async () =>
      (
        container.querySelector(
          '[aria-label="sidePanel.back"]',
        ) as HTMLButtonElement
      ).click(),
    );
    expect(relationshipButtons()).toHaveLength(RELATIONSHIP_PREVIEW + 3);
    expect(toggle().getAttribute('aria-expanded')).toBe('true');
    expect(container.textContent).toContain('QBR notes');
    expect(container.querySelector('[data-slot="panel-body"]')).toBe(body);
    expect(body.scrollTop).toBe(240);
    expect(document.activeElement).toBe(cite);
  });

  it('shows only the chunk while it is open', async () => {
    await render({ detail: EVIDENCE_DETAIL });
    await act(async () =>
      (
        container.querySelector(
          'button[aria-label="settings.sources.graphrag.view.showEvidence"]',
        ) as HTMLButtonElement
      ).click(),
    );
    await act(async () => bodyButton('Account brief · § Overview')!.click());
    const visible = [
      ...container.querySelectorAll('[data-slot="panel-body"]'),
    ].filter((el) => !(el as HTMLElement).hidden);
    expect(visible).toHaveLength(1);
    expect(
      container.querySelectorAll('[data-slot="panel-header"]'),
    ).toHaveLength(1);
    // One title names the panel: the chunk's, not the entity's.
    expect(container.querySelectorAll('h2')).toHaveLength(1);
    expect(container.querySelector('h2')?.textContent).not.toBe(
      'Nordhaven Logistics B.V.',
    );
  });
});
