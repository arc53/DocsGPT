import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => {
  // The location words in German, so a location worded in the UI language shows.
  const german: Record<string, string> = {
    'settings.sources.chunkLocation.page': 'S. {{value}}',
    'settings.sources.chunkLocation.pages': 'S. {{value}}',
    'settings.sources.chunkLocation.row': 'Zeile {{value}}',
    'settings.sources.chunkLocation.rows': 'Zeilen {{value}}',
  };
  return {
    useTranslation: () => ({
      t: (key: string, opts?: Record<string, unknown>) =>
        key in german
          ? german[key].replace('{{value}}', String(opts?.value))
          : opts && 'tokens' in opts
            ? `${key}:${opts.tokens}`
            : opts && 'date' in opts
              ? `${key}:${opts.date}`
              : key,
    }),
  };
});

vi.mock('../hooks', () => ({
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));

const state = {
  preference: {
    token: 'tok',
    sourceDocs: [
      { id: 'src-1', name: 'Policies library', date: '', model: '' },
    ],
  },
};
vi.mock('react-redux', () => ({
  useSelector: (selector: (s: typeof state) => unknown) => selector(state),
}));

vi.mock('../api/services/userService', () => ({
  default: { getSourceChunk: vi.fn(), getDocumentChunks: vi.fn() },
}));

import userService from '../api/services/userService';
import { SidePanel } from '../components/ui/side-panel';
import type { AnswerSource } from './chatCompanion';
import CitationReader from './CitationReader';

const service = userService as unknown as {
  getSourceChunk: ReturnType<typeof vi.fn>;
  getDocumentChunks: ReturnType<typeof vi.fn>;
};

const json = (status: number, body: unknown) =>
  Promise.resolve({
    ok: status < 400,
    status,
    json: () => Promise.resolve(body),
  });

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const FILE: AnswerSource = {
  title: 'Leave policy.docx',
  text: 'Staff accrue 25 days...',
  source: 'Leave_policy.docx',
  source_id: 'src-1',
  chunk_key: 'a'.repeat(32),
};

const CHUNK = {
  success: true,
  chunk: {
    doc_id: '7',
    text: 'Staff accrue 25 days of **annual leave**.',
    metadata: { source: 'hr/Leave_policy.docx', token_count: 12 },
  },
  source: {
    id: 'src-1',
    name: 'HR handbook',
    type: 'local',
    kind: 'classic',
    date: '2026-09-01T12:00:00',
    access: 'viewer',
    allowed_actions: ['use'],
  },
  page_path: null,
};

describe('CitationReader', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    service.getSourceChunk.mockReset();
    service.getDocumentChunks.mockReset();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (source: AnswerSource, onBack = vi.fn()) => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <SidePanel
            variant="docked"
            surface="artifact"
            open
            onOpenChange={vi.fn()}
          >
            <CitationReader source={source} number={2} onBack={onBack} />
          </SidePanel>
        </MemoryRouter>,
      );
    });
    return onBack;
  };

  const header = () => container.querySelector('[data-slot="panel-header"]')!;
  const body = () => container.querySelector('[data-slot="panel-body"]')!;
  const button = (text: string) =>
    [...container.querySelectorAll('button')].find(
      (b) => b.textContent === text,
    );

  it('shows the full passage, rendered, with what is known about it', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    await render(FILE);

    // The excerpt's start rides along: a re-chunked source no longer has the
    // key, and the server searches it in the same pass.
    // A citation saved before documents had ids opens by its key alone.
    expect(service.getSourceChunk).toHaveBeenCalledWith(
      'src-1',
      'a'.repeat(32),
      'tok',
      'Staff accrue 25 days',
      undefined,
    );
    expect(header().querySelector('h2')?.textContent).toBe('Leave policy.docx');
    expect(header().textContent).toContain('HR handbook');
    // The number the answer cited it by, as a badge.
    expect(header().querySelector('[data-slot="badge"]')?.textContent).toBe(
      '2',
    );
    expect(body().querySelector('strong')?.textContent).toBe('annual leave');
    const rows = [...body().querySelectorAll('dt')].map((dt) => dt.textContent);
    expect(rows).toEqual([
      'conversation.sources.reader.knowledge',
      'conversation.sources.reader.file',
      'conversation.sources.reader.length',
    ]);
    expect(body().textContent).toContain('hr/Leave_policy.docx');
    expect(body().textContent).toContain(
      'conversation.sources.reader.tokens:12',
    );
    expect(body().querySelector('[role="note"]')).toBeNull();
    // The source's last sync is not when this passage was added.
    expect(body().textContent).not.toContain('2026');
  });

  it("opens text other documents share in the cited one's copy", async () => {
    const docId = '0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a';
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        chunk: {
          ...CHUNK.chunk,
          metadata: {
            source: 'stored/7f3a.docx',
            path: 'hr/Leave policy.docx',
            doc_id: docId,
          },
        },
      }),
    );
    await render({
      ...FILE,
      title: 'API / Authentication',
      doc_id: docId,
    });

    expect(service.getSourceChunk).toHaveBeenCalledWith(
      'src-1',
      'a'.repeat(32),
      'tok',
      'Staff accrue 25 days',
      docId,
    );
    // A title is a name: shown whole.
    expect(header().querySelector('h2')?.textContent).toBe(
      'API / Authentication',
    );
    // The document's path, not the name it is stored under.
    expect(body().textContent).toContain('hr/Leave policy.docx');
    expect(body().textContent).not.toContain('stored/7f3a.docx');
  });

  it('goes back to the list from the header arrow', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    const onBack = await render(FILE);
    const back = header().querySelector<HTMLButtonElement>(
      'button[aria-label="conversation.sources.reader.back"]',
    );
    await act(async () => back!.click());
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('shows the excerpt with a note for an answer saved without chunk keys', async () => {
    await render({
      title: 'Old.pdf',
      text: 'An excerpt saved long ago',
      source: 'Old.pdf',
    });
    expect(service.getSourceChunk).not.toHaveBeenCalled();
    expect(body().querySelector('[role="note"]')?.textContent).toContain(
      'conversation.sources.reader.excerptOnly',
    );
    expect(body().textContent).toContain('An excerpt saved long ago');
  });

  it('says the passage is gone when neither its key nor its excerpt finds it', async () => {
    service.getSourceChunk.mockReturnValue(
      json(404, { message: 'Chunk not found', reason: 'chunk_missing' }),
    );
    await render(FILE);
    expect(service.getDocumentChunks).not.toHaveBeenCalled();
    expect(body().querySelector('[role="note"]')?.textContent).toContain(
      'conversation.sources.reader.missing',
    );
    expect(body().textContent).toContain('Staff accrue 25 days');
  });

  it.each([
    [403, { message: 'Forbidden' }],
    [404, { message: 'Source not found' }],
    // Only the reason code means "gone", never the message text.
    [404, { message: 'Chunk not found' }],
  ])(
    'falls back to the excerpt when the source is out of reach (%s)',
    async (status, payload) => {
      service.getSourceChunk.mockReturnValue(json(status, payload));
      await render(FILE);
      expect(service.getDocumentChunks).not.toHaveBeenCalled();
      expect(body().querySelector('[role="note"]')?.textContent).toContain(
        'conversation.sources.reader.forbidden',
      );
    },
  );

  it('shows only the excerpt when the store cannot look chunks up', async () => {
    service.getSourceChunk.mockReturnValue(
      json(501, { reason: 'unsupported' }),
    );
    await render(FILE);
    expect(body().querySelector('[role="note"]')?.textContent).toContain(
      'conversation.sources.reader.excerptOnly',
    );
    expect(button('retry')).toBeUndefined();
  });

  it('offers a retry when the load fails', async () => {
    service.getSourceChunk.mockReturnValueOnce(json(500, {}));
    await render(FILE);
    expect(body().textContent).toContain(
      'conversation.sources.reader.loadFailed',
    );

    service.getSourceChunk.mockReturnValueOnce(json(200, CHUNK));
    await act(async () => button('retry')?.click());
    expect(service.getSourceChunk).toHaveBeenCalledTimes(2);
    expect(body().querySelector('strong')?.textContent).toBe('annual leave');
  });

  it('opens a web source in a new tab from the footer', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    await render({
      ...FILE,
      title: 'Pricing',
      source: 'https://example.com/pricing',
    });
    const link = container.querySelector<HTMLAnchorElement>(
      '[data-slot="panel-footer"] a',
    );
    expect(link?.getAttribute('href')).toBe('https://example.com/pricing');
    expect(link?.getAttribute('target')).toBe('_blank');
    expect(link?.getAttribute('rel')).toBe('noopener noreferrer');
    const rows = [...body().querySelectorAll('dt')].map((dt) => dt.textContent);
    expect(rows).toContain('conversation.sources.reader.link');
    // The address in the details is a link to the page too.
    const rowLink =
      body().querySelector<HTMLAnchorElement>('dd a[href^="http"]');
    expect(rowLink?.getAttribute('href')).toBe('https://example.com/pricing');
    expect(rowLink?.textContent).toContain('https://example.com/pricing');
    expect(rowLink?.getAttribute('target')).toBe('_blank');
    expect(rowLink?.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it('keeps the saved file label when a linkless citation loads a web page', async () => {
    const address = 'HTTPS://example.com/Today';
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        chunk: { ...CHUNK.chunk, metadata: { source: address, url: address } },
      }),
    );
    await render(FILE);
    expect(body().textContent).toContain(FILE.source);
    expect(body().textContent).not.toContain(address);
    expect(container.querySelector('a[target="_blank"]')).toBeNull();
  });

  it('keeps the saved address even when the current chunk has another one', async () => {
    const saved = 'https://example.com/Original';
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        chunk: { ...CHUNK.chunk, metadata: { url: 'https://example.com/New' } },
      }),
    );
    await render({ ...FILE, url: saved });
    const links = container.querySelectorAll('a[target="_blank"]');
    expect([...links].map((link) => link.getAttribute('href'))).toEqual([
      saved,
      saved,
    ]);
  });

  it('labels a wiki chunk with its page', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        source: { ...CHUNK.source, kind: 'wiki' },
        chunk: { ...CHUNK.chunk, metadata: { source: '/guide/leave.md' } },
        page_path: '/guide/leave.md',
      }),
    );
    await render(FILE);
    const rows = [...body().querySelectorAll('dt')].map((dt) => dt.textContent);
    expect(rows).toContain('conversation.sources.reader.page');
    expect(body().textContent).toContain('/guide/leave.md');
  });
  it('keeps the relevance and citation number together outside the fixed controls', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    await render({ ...FILE, relevance: 0.45 });
    // At 360px the German relevance and fixed controls together left
    // only 14px for the title, pushing the passage out of the reader.
    const meta = header().querySelector('[data-slot="panel-metadata"]')!;
    expect(meta.textContent).toContain(
      'conversation.sources.relevance.possible',
    );
    expect(meta.querySelector('[data-slot="badge"]')?.textContent).toBe('2');
    expect(meta.querySelector('button')).toBeNull();
    await render(FILE);
    expect(header().textContent).not.toContain(
      'conversation.sources.relevance',
    );
  });

  it('says a withheld source was left out, and looks it up by its key alone', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    await render({
      ...FILE,
      text: '[Withheld by a content policy.]...',
      withheld: 'policy',
    });
    // The placeholder is not the passage's start, so it is not searched.
    expect(service.getSourceChunk).toHaveBeenCalledWith(
      'src-1',
      'a'.repeat(32),
      'tok',
      undefined,
      undefined,
    );
    const note = container.querySelector<HTMLElement>(
      '[data-testid="citation-withheld"]',
    )!;
    expect(note.textContent).toBe('conversation.sources.reader.withheld');
    expect(note.className).toContain('text-warning');
    expect(header().textContent).toContain('conversation.sources.withheld');
  });
});

describe('CitationReader › Open in Knowledge', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    service.getSourceChunk.mockReset();
    service.getDocumentChunks.mockReset();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (source: AnswerSource) => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <SidePanel
            variant="docked"
            surface="artifact"
            open
            onOpenChange={vi.fn()}
          >
            <CitationReader source={source} number={1} onBack={vi.fn()} />
          </SidePanel>
        </MemoryRouter>,
      );
    });
  };

  const knowledgeLink = () => {
    const anchor = [
      ...container.querySelectorAll<HTMLAnchorElement>(
        '[data-slot="panel-footer"] a',
      ),
    ].find(
      (a) => a.textContent === 'conversation.sources.reader.openInKnowledge',
    );
    return anchor ? new URL(anchor.getAttribute('href')!, 'http://x') : null;
  };

  it('links the chunk, found by its excerpt, in its file', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    await render(FILE);
    const url = knowledgeLink()!;
    expect(url.pathname).toBe('/settings/knowledge');
    expect(url.searchParams.get('source')).toBe('src-1');
    expect(url.searchParams.get('chunk')).toBe('7');
    expect(url.searchParams.get('q')).toBe('Staff accrue 25 days');
    expect(url.searchParams.get('path')).toBe('hr/Leave_policy.docx');
  });

  it('links a wiki chunk by its page', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        source: { ...CHUNK.source, kind: 'wiki' },
        page_path: 'guide/leave.md',
      }),
    );
    await render(FILE);
    const url = knowledgeLink()!;
    expect(url.searchParams.get('wikiPage')).toBe('guide/leave.md');
    expect(url.searchParams.get('chunk')).toBeNull();
  });

  it('links a re-chunked passage by the chunk the server found', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        chunk: { doc_id: '9', text: 'Staff accrue 25 days.', metadata: {} },
      }),
    );
    await render(FILE);
    expect(knowledgeLink()?.searchParams.get('chunk')).toBe('9');
  });

  const anchorByText = (text: string) =>
    [...container.querySelectorAll<HTMLAnchorElement>('a')].find(
      (a) => a.textContent === text,
    );

  it('links the knowledge name back to the source', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    await render(FILE);
    const url = new URL(
      anchorByText('HR handbook')!.getAttribute('href')!,
      'http://x',
    );
    expect(url.pathname).toBe('/settings/knowledge');
    expect([...url.searchParams.keys()]).toEqual(['source']);
    expect(url.searchParams.get('source')).toBe('src-1');
  });

  it("opens a wiki passage's page links in Knowledge, web links in a new tab", async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        source: { ...CHUNK.source, kind: 'wiki' },
        chunk: {
          ...CHUNK.chunk,
          text: 'See [runbook](../engineering/runbook.md) and [site](https://arc53.com).',
          metadata: { source: '/people/leave.md' },
        },
        page_path: '/people/leave.md',
      }),
    );
    await render(FILE);
    const runbook = new URL(
      anchorByText('runbook')!.getAttribute('href')!,
      'http://x',
    );
    expect(runbook.searchParams.get('wikiPage')).toBe('engineering/runbook.md');
    expect(anchorByText('runbook')!.getAttribute('target')).toBeNull();
    expect(anchorByText('site')!.getAttribute('target')).toBe('_blank');
  });

  it("leaves a wiki excerpt's links and the name as text when the source is out of reach", async () => {
    service.getSourceChunk.mockReturnValue(json(403, {}));
    await render({
      ...FILE,
      source_id: 'other',
      source: '/people/leave.md',
      text: 'See [runbook](/engineering/runbook.md)...',
    });
    expect(anchorByText('runbook')).toBeUndefined();
    expect(container.textContent).toContain('See runbook');
  });

  it('offers no link when only the excerpt is shown', async () => {
    service.getSourceChunk.mockReturnValue(json(403, {}));
    await render(FILE);
    expect(knowledgeLink()).toBeNull();
    expect(container.querySelector('[data-slot="panel-footer"]')).toBeNull();
  });
});

describe('CitationReader › provenance', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    service.getSourceChunk.mockReset();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (source: AnswerSource, answeredAt?: string) => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <SidePanel
            variant="docked"
            surface="artifact"
            open
            onOpenChange={vi.fn()}
          >
            <CitationReader
              source={source}
              number={1}
              onBack={vi.fn()}
              answeredAt={answeredAt}
            />
          </SidePanel>
        </MemoryRouter>,
      );
    });
  };

  const body = () => container.querySelector('[data-slot="panel-body"]')!;
  const facts = () =>
    Object.fromEntries(
      [...body().querySelectorAll('dt')].map((dt) => [
        dt.textContent!.replace('conversation.sources.reader.', ''),
        dt.nextElementSibling?.textContent ?? '',
      ]),
    );
  const changedAlert = () =>
    [...body().querySelectorAll('[role="alert"]')].find((alert) =>
      alert.textContent?.includes('conversation.sources.reader.changed'),
    );

  const LABELLED: AnswerSource = {
    ...FILE,
    location: 'p. 14, § 7 Liability',
    date: '2026-03-18',
    author: 'Halvorsen Logistik AS',
  };

  it('lists what the answer was told about the passage, and when its document was indexed', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'key',
        indexed_at: '2026-11-28T10:00:00+00:00',
        labels: {
          location: 'p. 15',
          date: '2026-04-01',
          author: 'Someone else',
        },
      }),
    );
    await render(LABELLED, '2026-11-30T09:00:00');
    expect(Object.keys(facts())).toEqual([
      'knowledge',
      'file',
      'location',
      'date',
      'author',
      'indexed',
      'length',
    ]);
    // What the model was told wins over today's chunk.
    expect(facts().location).toBe('p. 14, § 7 Liability');
    expect(facts().author).toBe('Halvorsen Logistik AS');
    expect(facts().date).toBe('18/03/2026');
    expect(facts().indexed).toBe('28/11/2026');
    expect(changedAlert()).toBeUndefined();
  });

  it('words the location in the UI language from the parts sent beside it', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, { ...CHUNK, matched: 'key', labels: {} }),
    );
    await render({
      ...LABELLED,
      loc: { page_start: 14, heading_path: ['7 Liability'] },
    });
    expect(facts().location).toBe('S. 14, § 7 Liability');
  });

  it("words today's chunk's location in the UI language for a changed passage", async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'excerpt',
        labels: {
          location: 'Q1, rows 2–40',
          loc: { sheet: 'Q1', row_start: 2, row_end: 40 },
        },
      }),
    );
    await render(LABELLED);
    expect(facts().location).toBe('Q1, Zeilen 2–40');
  });

  it('shows the stored English location of an answer saved without its parts', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, { ...CHUNK, matched: 'key', labels: {} }),
    );
    await render(LABELLED);
    expect(facts().location).toBe('p. 14, § 7 Liability');
  });

  it('shows no location when neither the answer nor the chunk has one', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, { ...CHUNK, matched: 'key', labels: { loc: null } }),
    );
    await render({ ...FILE, loc: null });
    expect(facts()).not.toHaveProperty('location');
  });

  it("falls back on the current chunk's facts when the answer has none", async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'key',
        indexed_at: null,
        labels: { location: 'p. 3', date: '2026-02-01' },
      }),
    );
    await render(FILE);
    expect(Object.keys(facts())).toEqual([
      'knowledge',
      'file',
      'location',
      'date',
      'length',
    ]);
    expect(facts().location).toBe('p. 3');
    expect(facts().date).toBe('01/02/2026');
  });

  it('says a passage found by its key but re-indexed later was indexed after the answer, without a warning', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'key',
        indexed_at: '2026-12-02T08:00:00+00:00',
        labels: {},
      }),
    );
    await render(FILE, '2026-11-30T09:00:00');
    expect(facts().indexed).toBe(
      'conversation.sources.reader.indexedAfter:02/12/2026',
    );
    expect(changedAlert()).toBeUndefined();
  });

  it('warns that a passage found by its excerpt changed, and describes the current text', async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'excerpt',
        indexed_at: '2026-12-02T08:00:00+00:00',
        labels: { location: 'p. 14, § 7 Liability', date: '2026-12-01' },
      }),
    );
    await render(LABELLED, '2026-11-30T09:00:00');
    const alert = changedAlert()!;
    expect(alert.className).toContain('text-warning');
    // The text shown is today's, so its facts are today's chunk's first.
    expect(facts().date).toBe('01/12/2026');
    expect(facts().indexed).toBe(
      'conversation.sources.reader.indexedAfter:02/12/2026',
    );
  });

  it("leaves out the answer's location for an edited passage that lost its own", async () => {
    // A text edit drops the chunk's place in its document (update_chunk),
    // so the answer's page no longer describes the text shown.
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'excerpt',
        indexed_at: '2026-12-02T08:00:00+00:00',
        labels: { date: '2026-12-01' },
      }),
    );
    await render(LABELLED, '2026-11-30T09:00:00');
    expect(changedAlert()).toBeDefined();
    expect(facts()).not.toHaveProperty('location');
    // The document's own facts still hold for its edited text.
    expect(facts().date).toBe('01/12/2026');
    expect(facts().author).toBe('Halvorsen Logistik AS');
  });

  it("keeps the answer's facts for a passage that is gone", async () => {
    service.getSourceChunk.mockReturnValue(
      json(404, { message: 'Chunk not found', reason: 'chunk_missing' }),
    );
    await render(LABELLED);
    expect(body().querySelector('[role="note"]')?.textContent).toContain(
      'conversation.sources.reader.missing',
    );
    expect(facts().location).toBe('p. 14, § 7 Liability');
    expect(facts().date).toBe('18/03/2026');
    expect(facts()).not.toHaveProperty('indexed');
    expect(changedAlert()).toBeUndefined();
  });

  const alertWith = (key: string) =>
    [...body().querySelectorAll('[data-slot="alert-description"]')].find(
      (el) => el.textContent === `conversation.sources.reader.${key}`,
    );

  it("says a re-cut passage is unchanged, and keeps the answer's location", async () => {
    // Found by its excerpt with the whole cited text still in the document:
    // only the chunk around it was cut differently.
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'recut',
        other_document: false,
        indexed_at: '2026-11-28T10:00:00+00:00',
        labels: { location: 'p. 13', date: '2026-04-01', author: 'Someone' },
      }),
    );
    await render(LABELLED, '2026-11-30T09:00:00');
    expect(changedAlert()).toBeUndefined();
    expect(alertWith('recut')).toBeDefined();
    expect(facts().location).toBe('p. 14, § 7 Liability');
    expect(facts().date).toBe('18/03/2026');
    expect(facts().indexed).toBe('28/11/2026');
  });

  it("never fills a re-cut passage's location from the chunk it now starts in", async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'recut',
        indexed_at: null,
        labels: { location: 'p. 13', date: '2026-04-01' },
      }),
    );
    await render(FILE);
    expect(facts()).not.toHaveProperty('location');
    // The document's own facts still hold: it is the same document.
    expect(facts().date).toBe('01/04/2026');
  });

  it("shows another document's copy as that, with none of its facts or the answer's", async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        chunk: { ...CHUNK.chunk, metadata: { path: 'b.pdf', token_count: 12 } },
        matched: 'key',
        other_document: true,
        indexed_at: '2026-12-02T08:00:00+00:00',
        labels: { location: 'p. 7', date: '2026-04-01', author: 'Someone' },
      }),
    );
    await render(LABELLED, '2026-11-30T09:00:00');
    expect(alertWith('otherDocument')).toBeDefined();
    expect(alertWith('otherDocumentChanged')).toBeUndefined();
    expect(changedAlert()).toBeUndefined();
    expect(Object.keys(facts())).toEqual(['knowledge', 'file', 'length']);
    expect(facts().file).toBe('b.pdf');
  });

  it("names another document's file, not the cited page's link, for its copy", async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        chunk: { ...CHUNK.chunk, metadata: { path: 'b.pdf', token_count: 12 } },
        matched: 'key',
        other_document: true,
      }),
    );
    await render({ ...LABELLED, source: 'https://example.com/pricing' });
    expect(alertWith('otherDocument')).toBeDefined();
    // The text shown is the other document's: the cited page's address would
    // lead somewhere else.
    expect(facts()).not.toHaveProperty('link');
    expect(facts().file).toBe('b.pdf');
    expect(
      container.querySelector('a[href="https://example.com/pricing"]'),
    ).toBeNull();
  });

  it("says another document's passage only starts the same way", async () => {
    service.getSourceChunk.mockReturnValue(
      json(200, {
        ...CHUNK,
        matched: 'excerpt',
        other_document: true,
        indexed_at: '2026-12-02T08:00:00+00:00',
        labels: { location: 'p. 7' },
      }),
    );
    await render(LABELLED, '2026-11-30T09:00:00');
    expect(alertWith('otherDocumentChanged')).toBeDefined();
    expect(changedAlert()).toBeUndefined();
    expect(facts()).not.toHaveProperty('location');
    expect(facts()).not.toHaveProperty('indexed');
  });

  it('reads an answer looked up before the server sent these fields as found by its key', async () => {
    service.getSourceChunk.mockReturnValue(json(200, CHUNK));
    await render(LABELLED);
    expect(changedAlert()).toBeUndefined();
    expect(alertWith('recut')).toBeUndefined();
    expect(alertWith('otherDocument')).toBeUndefined();
    expect(facts().location).toBe('p. 14, § 7 Liability');
  });
});
