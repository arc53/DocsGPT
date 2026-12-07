import { act, StrictMode, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import type { MenuOption } from '../ui/dropdown-menu';
import type { RowMenuContext, TreeBrowserController } from './types';

const { state } = vi.hoisted(() => ({
  state: {
    structure: {} as Record<string, unknown>,
    chunks: [] as Record<string, unknown>[],
    // Beside the tree in the response: fetch_failures, manual_chunks.
    extra: {} as Record<string, unknown>,
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts ? `${key} ${JSON.stringify(opts)}` : key,
  }),
}));

vi.mock('react-redux', () => ({
  useSelector: () => null,
  useDispatch: () => vi.fn(),
}));

vi.mock('../../hooks', () => ({
  useDarkTheme: () => [false],
  useDebouncedValue: (value: unknown) => value,
  useLoaderState: (initial: boolean) => useState(initial),
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
  useOutsideAlerter: () => undefined,
}));

vi.mock('../../api/services/userService', () => ({
  default: {
    getDirectoryStructure: vi.fn(async () => ({
      json: async () => ({
        directory_structure: state.structure,
        ...state.extra,
      }),
    })),
    getDocumentChunks: vi.fn(async () => ({
      ok: true,
      json: async () => ({
        page: 1,
        per_page: 12,
        total: state.chunks.length,
        chunks: state.chunks,
      }),
    })),
    updateChunk: vi.fn(async () => ({
      ok: true,
      json: async () => ({ chunk_id: 'c1' }),
    })),
    deleteChunk: vi.fn(async () => ({ ok: true })),
    getSourceDocument: vi.fn(async () => ({
      ok: true,
      json: async () => ({
        success: true,
        document: { title: 'Master Services Agreement', path: 'readme.md' },
        fetch_failure: null,
      }),
    })),
  },
}));

import i18next from 'i18next';

import userService from '../../api/services/userService';
import TreeBrowser from './TreeBrowser';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const SOURCES = 'settings.sources.label';

/** A ref for the tree's controller, set once it mounts. */
const newControllerRef =
  (): React.MutableRefObject<TreeBrowserController | null> => ({
    current: null,
  });

const NESTED = {
  legal: {
    '2024': { 'msa.pdf': { type: 'pdf', size_bytes: 10, token_count: 700 } },
  },
  'readme.md': { type: 'md', size_bytes: 5, token_count: 300 },
};

describe('TreeBrowser', () => {
  let container: HTMLDivElement;
  let root: Root;
  let onBack: ReturnType<typeof vi.fn<() => void>>;

  const render = async (
    structure: Record<string, unknown>,
    props: Partial<React.ComponentProps<typeof TreeBrowser>> = {},
  ) => {
    state.structure = structure;
    await act(async () => {
      root.render(
        <TreeBrowser
          docId="doc"
          sourceName="Contracts"
          onBackToDocuments={onBack}
          columnOrder="size-first"
          topRightAction={<button type="button">Add file</button>}
          {...props}
        />,
      );
    });
  };

  beforeEach(() => {
    onBack = vi.fn<() => void>();
    state.chunks = [];
    state.extra = {};
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const rows = () =>
    Array.from(container.querySelectorAll('tbody tr')).map((tr) =>
      tr.querySelector('td')?.textContent?.trim(),
    );

  /** The status mark after a row's or an item's name, by its level. */
  const markIn = (el: Element | null | undefined) =>
    el
      ?.querySelector('[data-slot="status-mark"]')
      ?.getAttribute('data-level') ?? null;
  const tableRow = (text: string) =>
    Array.from(container.querySelectorAll('tbody tr')).find((tr) =>
      tr.querySelector('td')?.textContent?.includes(text),
    );
  const FAILURES = {
    fetch_failures: {
      'readme.md': {
        failures: 5,
        error: 'read timed out',
        since: '2026-12-01T00:00:00+00:00',
        stale: true,
      },
      'legal/2024/msa.pdf': { failures: 2, error: 'reset', stale: false },
    },
  };

  it("marks a file five syncs couldn't fetch with a warning icon, one still retrying with an info icon", async () => {
    state.extra = FAILURES;
    await render(NESTED);

    const readme = tableRow('readme.md');
    expect(markIn(readme)).toBe('warning');
    const mark = readme?.querySelector('[data-slot="status-mark"]');
    // Named by its word, not drawn as a pill.
    expect(mark?.getAttribute('aria-label')).toBe(
      'settings.sources.fetchFailing',
    );
    expect(mark?.getAttribute('tabindex')).toBe('0');
    expect(readme?.querySelector('[data-slot="badge"]')).toBeNull();
    // The folder holding the retrying file carries its mark.
    expect(markIn(tableRow('legal'))).toBe('info');
    // The navigator mirrors the table, with no tab stop inside its list.
    expect(markIn(navItem('readme.md'))).toBe('warning');
    expect(markIn(navItem('legal'))).toBe('info');
    expect(
      navItem('readme.md')
        ?.querySelector('[data-slot="status-mark"]')
        ?.hasAttribute('tabindex'),
    ).toBe(false);
  });

  it("a click on a row's mark stays on the mark; in the navigator it still opens the item", async () => {
    state.extra = FAILURES;
    await render(NESTED);
    const bar = () => container.querySelector('[data-testid="item-bar"]');

    await act(async () =>
      tableRow('readme.md')!
        .querySelector<HTMLElement>('[data-slot="status-mark"]')!
        .click(),
    );
    expect(bar()).toBeNull();
    await act(async () =>
      tableRow('legal')!
        .querySelector<HTMLElement>('[data-slot="status-mark"]')!
        .click(),
    );
    expect(rows()).toContain('legal');

    await act(async () =>
      navItem('readme.md')!
        .querySelector<HTMLElement>('[data-slot="status-mark"]')!
        .click(),
    );
    expect(bar()?.textContent).toContain('readme.md');
  });

  it('a folder carries its worst file: a stale one over a retrying one', async () => {
    state.extra = {
      fetch_failures: {
        'legal/2024/msa.pdf': { failures: 7, error: 'gone', stale: true },
        'legal/nda.pdf': { failures: 1, error: 'reset', stale: false },
        // A path the tree no longer holds marks nothing.
        'gone/old.pdf': { failures: 9, stale: true },
      },
    };
    await render({
      legal: {
        '2024': { 'msa.pdf': { type: 'pdf' } },
        'nda.pdf': { type: 'pdf' },
      },
      'readme.md': { type: 'md' },
    });

    expect(markIn(tableRow('legal'))).toBe('warning');
    expect(markIn(tableRow('readme.md'))).toBeNull();
  });

  it("the open file says couldn't fetch as a tag after its name, with since when beside its size", async () => {
    state.extra = FAILURES;
    await render(NESTED);
    await act(async () => (tableRow('readme.md') as HTMLElement).click());

    const bar = container.querySelector('[data-testid="item-bar"]');
    const tag = bar?.querySelector('[data-slot="badge"]');
    expect(tag?.getAttribute('data-variant')).toBe('warning');
    expect(tag?.textContent).toBe('settings.sources.fetchFailing');
    expect(bar?.textContent).toContain('settings.sources.fetchFailingSince');
  });

  it("a file row's ⋯ has Details after View, which opens its panel and selects the row", async () => {
    state.extra = { provider: 'google_drive' };
    await render(NESTED, { getRowMenuOptions: rowMenu });
    const row = () =>
      Array.from(container.querySelectorAll('tbody tr')).find((tr) =>
        tr.textContent?.includes('readme.md'),
      ) as HTMLElement;
    const trigger = row().querySelector<HTMLButtonElement>(
      'button[aria-label="settings.sources.menuAlt"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      trigger.click();
    });
    const items = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    );
    expect(items.map((el) => el.textContent)).toEqual([
      'settings.sources.view',
      'settings.sources.details.action',
      'open readme.md',
      'delete readme.md',
    ]);
    await act(async () => items[1].click());
    expect(userService.getSourceDocument).toHaveBeenLastCalledWith(
      'doc',
      'readme.md',
      null,
      undefined,
    );
    const panel = document.querySelector('[role="dialog"]')!;
    expect(panel.textContent).toContain('Master Services Agreement');
    expect(row().getAttribute('aria-current')).toBe('true');
  });

  it("a chunk's Document row opens the open file's Details, for the chunk's own document", async () => {
    state.chunks = [
      {
        doc_id: 'c1',
        text: 'a',
        metadata: { path: 'legal/2024/msa.pdf', doc_id: 'd-msa' },
      },
    ];
    await render(NESTED);
    await act(async () => (tableRow('legal') as HTMLElement).click());
    await act(async () => (tableRow('2024') as HTMLElement).click());
    await act(async () => (tableRow('msa.pdf') as HTMLElement).click());
    const button = (text: string) =>
      Array.from(
        document.body.querySelectorAll<HTMLButtonElement>('button'),
      ).find((el) => el.textContent?.trim() === text)!;
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('button[data-slot="card"]')!
        .click(),
    );
    await act(async () =>
      button('settings.sources.chunkDetails.details').click(),
    );
    await act(async () => button('legal/2024/msa.pdf').click());
    expect(userService.getSourceDocument).toHaveBeenLastCalledWith(
      'doc',
      'legal/2024/msa.pdf',
      null,
      'd-msa',
    );
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();
    state.chunks = [];
  });

  it('lists the hand-added chunks whose file is gone under Added by hand, last in the table and the navigator', async () => {
    state.extra = {
      manual_chunks: { total: 3, unattached: 2, unattached_tokens: 94 },
    };
    state.chunks = [
      { doc_id: 'm1', text: 'one', metadata: {} },
      { doc_id: 'm2', text: 'two', metadata: {} },
    ];
    await render(NESTED);

    // One line, with its chunk count and its tokens; no mark (a kind).
    const group = tableRow('settings.sources.addedByHand') as HTMLElement;
    expect(rows().at(-1)).toContain('settings.sources.addedByHand');
    expect(group.textContent).toContain('settings.sources.chunkCount');
    expect(group.textContent).toContain('94');
    expect(group.textContent).not.toContain('settings.sources.addedByHandHint');
    expect(markIn(group)).toBeNull();
    const items = Array.from(
      container.querySelectorAll('[data-slot="command-item"]'),
    );
    expect(items.at(-1)?.textContent).toBe('settings.sources.addedByHand2');

    await act(async () => (items.at(-1) as HTMLElement).click());

    const call = vi.mocked(userService.getDocumentChunks).mock.calls.at(-1)!;
    expect(call[4]).toBeUndefined();
    expect(call[7]).toBe('unattached');
    expect(items.at(-1)?.getAttribute('data-checked')).toBe('true');
    // The hint moves to the open group's bar.
    expect(
      container.querySelector('[data-testid="item-bar"]')?.textContent,
    ).toContain('settings.sources.addedByHandHint');
  });

  it('a hand-added chunk says so on its meta line, and inside the group names the file it was added to', async () => {
    state.chunks = [
      {
        doc_id: 'm1',
        text: 'note',
        metadata: { chunk_origin: 'manual', source: 'readme.md' },
      },
    ];
    await render(NESTED);
    await act(async () => (tableRow('readme.md') as HTMLElement).click());
    const tiles = () =>
      Array.from(container.querySelectorAll('button[data-slot="card"]'));

    // A kind, not a status: a meta item, no pill.
    const meta = tiles()[0].querySelector('[data-slot="meta-line"]');
    expect(meta?.textContent).toContain('settings.sources.addedByHand');
    expect(tiles()[0].querySelector('[data-slot="badge"]')).toBeNull();

    state.extra = { manual_chunks: { total: 2, unattached: 2 } };
    state.chunks = [
      {
        doc_id: 'm2',
        text: 'gone',
        metadata: {
          chunk_origin: 'manual',
          filename: 'Rate Annex 2025.pdf',
          path: 'annex/Rate Annex 2025.pdf',
        },
      },
      {
        doc_id: 'm3',
        text: 'loose',
        metadata: { chunk_origin: 'manual', source: 'Contracts' },
      },
    ];
    await act(async () => root.unmount());
    root = createRoot(container);
    await render(NESTED);
    await act(async () =>
      (tableRow('settings.sources.addedByHand') as HTMLElement).click(),
    );

    const [annex, loose] = tiles().map(
      (tile) => tile.querySelector('[data-slot="meta-line"]')?.textContent,
    );
    expect(annex).toContain('Rate Annex 2025.pdf');
    expect(annex).not.toContain('settings.sources.addedByHand');
    // Added outside any file: the source's own name is no file.
    expect(loose).toContain('settings.sources.noFile');
  });

  it('with one file, the Added by hand group is a second thing to open: the table shows', async () => {
    state.extra = { manual_chunks: { total: 1, unattached: 1 } };
    await render({ 'readme.md': { type: 'md', size_bytes: 5 } });

    expect(rows()).toHaveLength(2);
    expect(rows()[0]).toBe('readme.md');
  });

  it('holds its columns so a long name truncates instead of pushing Tokens out', async () => {
    await render(NESTED);
    expect(container.querySelector('table')?.className).toContain(
      'table-fixed',
    );
  });

  it("Added by hand's token total follows an edit and a delete inside it", async () => {
    state.extra = { manual_chunks: { unattached: 2, unattached_tokens: 300 } };
    state.chunks = [
      { doc_id: 'm1', text: 'one', metadata: { token_count: 100 } },
      { doc_id: 'm2', text: 'two', metadata: { token_count: 200 } },
    ];
    await render(NESTED);
    await act(async () =>
      (tableRow('settings.sources.addedByHand') as HTMLElement).click(),
    );
    const bar = () =>
      container.querySelector('[data-testid="item-bar"]')?.textContent ?? '';
    expect(bar()).toContain('"tokens":"300"');
    const button = (text: string) =>
      Array.from(document.body.querySelectorAll('button')).find(
        (el) => el.textContent?.trim() === text,
      )!;

    // An edit that changes a chunk's length: the count stays, the tokens move.
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('button[data-slot="card"]')!
        .click(),
    );
    await act(async () => button('modals.chunk.edit').click());
    const field = document.body.querySelector<HTMLTextAreaElement>(
      '[role="dialog"] textarea',
    )!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        'value',
      )!.set!.call(field, 'one, longer now');
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
    state.extra = { manual_chunks: { unattached: 2, unattached_tokens: 350 } };
    await act(async () => button('modals.chunk.save').click());
    expect(bar()).toContain('"tokens":"350"');

    // A delete: one chunk and its tokens leave the group.
    const trigger = document.body.querySelector<HTMLButtonElement>(
      'button[aria-label="settings.sources.menuAlt"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      trigger.click();
    });
    const del = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === 'modals.chunk.delete')!;
    await act(async () => del.click());
    state.chunks = state.chunks.slice(1);
    state.extra = { manual_chunks: { unattached: 1, unattached_tokens: 200 } };
    await act(async () => button('modals.chunk.delete').click());
    expect(userService.deleteChunk).toHaveBeenCalled();
    expect(bar()).toContain('"tokens":"200"');
    state.chunks = [];
  });

  it('an emptied Added by hand group closes and leaves the root', async () => {
    state.extra = { manual_chunks: { unattached: 1 } };
    await render({
      'readme.md': { type: 'md', size_bytes: 5 },
      'notes.md': { type: 'md', size_bytes: 5 },
    });
    const group = Array.from(container.querySelectorAll('tbody tr')).find(
      (tr) => tr.textContent?.includes('settings.sources.addedByHand'),
    ) as HTMLElement;
    // Its last chunk is gone by the time the list loads: the list reports a total of 0.
    state.chunks = [];
    await act(async () => group.click());

    expect(container.textContent).not.toContain(
      'settings.sources.addedByHandHint',
    );
    expect(rows()).toEqual(['readme.md', 'notes.md']);
  });

  it('shows a refreshed structure under StrictMode', async () => {
    // StrictMode mounts, unmounts and mounts again; a mounted flag that only
    // ever turns false dropped every refresh after a delete or an add.
    const controllerRef = newControllerRef();
    state.structure = NESTED;
    await act(async () => {
      root.render(
        <StrictMode>
          <TreeBrowser
            docId="doc"
            sourceName="Contracts"
            onBackToDocuments={onBack}
            columnOrder="size-first"
            topRightAction={null}
            controllerRef={controllerRef}
          />
        </StrictMode>,
      );
    });
    expect(rows()).toEqual(['legal', 'readme.md']);

    state.structure = {
      legal: NESTED.legal,
      'notes.md': { type: 'md', size_bytes: 5, token_count: 10 },
    };
    let refreshed = false;
    await act(async () => {
      refreshed = (await controllerRef.current?.refreshDirectory()) ?? false;
    });

    expect(refreshed).toBe(true);
    expect(rows()).toEqual(['legal', 'notes.md']);
  });

  const openRow = async (name: string) => {
    const row = Array.from(container.querySelectorAll('tr')).find(
      (tr) => tr.querySelector('td')?.textContent?.trim() === name,
    );
    if (!row) throw new Error(`no row ${name}`);
    await act(async () => row.click());
  };

  const crumbs = () =>
    Array.from(container.querySelectorAll('[data-slot="breadcrumb-item"]')).map(
      (el) => el.textContent,
    );

  const clickCrumb = async (label: string) => {
    const link = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[data-slot="breadcrumb-link"]',
      ),
    ).find((el) => el.textContent === label);
    if (!link) throw new Error(`no crumb link ${label}`);
    await act(async () => link.click());
  };

  const navItem = (label: string) =>
    Array.from(
      container.querySelectorAll<HTMLElement>(
        'nav[aria-label="settings.sources.files"] [data-slot="command-item"]',
      ),
    ).find((el) => el.textContent?.includes(label));

  const tile = () =>
    container.querySelector<HTMLButtonElement>('button[data-slot="card"]');

  const chunkListOpen = () =>
    container.textContent?.includes('settings.sources.searchChunks') ?? false;

  it('returns to the root and to a parent folder from the crumbs', async () => {
    await render(NESTED);
    await openRow('legal');
    await openRow('2024');
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'legal', '2024']);

    await clickCrumb('legal');
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'legal']);

    await clickCrumb('Contracts');
    expect(crumbs()).toEqual([SOURCES, 'Contracts']);
  });

  it('one header: the open file is the last crumb and a folder crumb returns to it', async () => {
    await render(NESTED);
    await openRow('legal');
    await openRow('2024');
    await openRow('msa.pdf');
    expect(crumbs()).toEqual([
      SOURCES,
      'Contracts',
      'legal',
      '2024',
      'msa.pdf',
    ]);
    expect(container.querySelectorAll('[data-slot="breadcrumb"]')).toHaveLength(
      1,
    );
    expect(chunkListOpen()).toBe(true);

    await clickCrumb('legal');
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'legal']);
    expect(rows()).toContain('2024');
  });

  // Bugs row 8: the app language's separators, not the browser's.
  it('formats the byline and token cells in the app language', async () => {
    const language = i18next.language;
    i18next.language = 'de';
    try {
      await render({
        'big.pdf': { type: 'pdf', size_bytes: 10, token_count: 12345 },
        'small.md': { type: 'md', size_bytes: 5, token_count: 300 },
      });
      expect(container.textContent).toContain(
        'settings.sources.filesByline {"count":2,"files":"2","tokens":"12.645"}',
      );
      const cells = Array.from(container.querySelectorAll('td')).map(
        (td) => td.textContent,
      );
      expect(cells).toContain('12.345');
    } finally {
      i18next.language = language;
    }
  });

  it('shows the byline, badge and actions', async () => {
    await render(NESTED, { badge: <span>BADGE</span>, statusLabel: 'Busy' });
    expect(container.textContent).toContain(
      'settings.sources.filesByline {"count":2,"files":"2","tokens":"1,000"}',
    );
    expect(container.textContent).toContain('BADGE');
    expect(container.textContent).toContain('Busy');
    expect(container.textContent).toContain('Add file');
    expect(
      container.querySelector('[data-slot="command-input"]'),
    ).not.toBeNull();
    // The old header search is gone; the navigator's filter replaces it.
    expect(container.textContent).not.toContain('settings.sources.searchFiles');
  });

  it('titles the truncated folder and file names in the table', async () => {
    await render(NESTED);
    const titles = Array.from(
      container.querySelectorAll('tbody td span.truncate'),
    ).map((el) => el.getAttribute('title'));
    expect(titles).toEqual(['legal', 'readme.md']);
  });

  it('opens folders and files from the navigator', async () => {
    await render(NESTED);
    await act(async () => navItem('legal')!.click());
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'legal']);
    expect(rows()).toEqual(['2024']);
    expect(navItem('legal')!.dataset.checked).toBeDefined();

    await act(async () => navItem('readme.md')!.click());
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'readme.md']);
    expect(chunkListOpen()).toBe(true);
    expect(navItem('readme.md')!.getAttribute('data-checked')).not.toBeNull();
  });

  it('no back button or .. row: the Sources crumb leaves the source', async () => {
    await render(NESTED);
    await openRow('legal');
    expect(container.querySelector('.lucide-arrow-left')).toBeNull();
    expect(rows()).not.toContain('..');

    await clickCrumb('Contracts');
    expect(onBack).not.toHaveBeenCalled();
    await clickCrumb(SOURCES);
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('an open chunk is the last crumb, and the file crumb closes it', async () => {
    state.chunks = [{ doc_id: 'c1', text: '# Rates', metadata: {} }];
    await render(NESTED);
    await openRow('readme.md');
    await act(async () => tile()!.click());
    expect(crumbs()).toEqual([
      SOURCES,
      'Contracts',
      'readme.md',
      'settings.sources.chunkCrumb {"n":1}',
    ]);

    await clickCrumb('readme.md');
    expect(tile()).not.toBeNull();
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'readme.md']);
  });

  it('a saved chunk whose place is unknown keeps an unnumbered crumb', async () => {
    state.chunks = [{ doc_id: 'c1', text: '# Rates', metadata: {} }];
    await render(NESTED);
    await openRow('readme.md');
    await act(async () => tile()!.click());
    const button = (text: string) =>
      Array.from(document.body.querySelectorAll('button')).find(
        (el) => el.textContent?.trim() === text,
      )!;
    await act(async () => button('modals.chunk.edit').click());
    // After the save, the probed positions no longer hold the chunk.
    state.chunks = [];
    const field = document.body.querySelector<HTMLTextAreaElement>(
      '[role="dialog"] textarea',
    )!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        'value',
      )!.set!.call(field, '# Rates edited');
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button('modals.chunk.save').click());
    expect(crumbs()).toEqual([
      SOURCES,
      'Contracts',
      'readme.md',
      'settings.sources.chunkCrumbUnplaced',
    ]);

    await clickCrumb('readme.md');
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'readme.md']);
  });

  it('a one-file source opens straight on its chunk list', async () => {
    await render({ 'report.pdf': { type: 'pdf', display_name: 'Report' } });
    expect(
      container.querySelector('nav[aria-label="settings.sources.files"]'),
    ).toBeNull();
    expect(container.querySelector('table')).toBeNull();
    expect(chunkListOpen()).toBe(true);
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'Report']);
    expect(
      container.querySelectorAll('[data-slot="breadcrumb-link"]'),
    ).toHaveLength(1);

    await clickCrumb(SOURCES);
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('a one-file source inside a folder also opens straight on it', async () => {
    await render({ docs: { 'a.pdf': { type: 'pdf' } } });
    expect(
      container.querySelector('nav[aria-label="settings.sources.files"]'),
    ).toBeNull();
    expect(container.querySelector('table')).toBeNull();
    expect(chunkListOpen()).toBe(true);
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'a.pdf']);
  });

  // The title row holds source-level actions only: a one-file source's
  // file actions are not moved into it.
  it("a one-file source keeps its file's menu out of the title row", async () => {
    const getRowMenuOptions = vi.fn(
      ({ defaultViewOption, name }: RowMenuContext): MenuOption[] => [
        defaultViewOption,
        { label: `delete ${name}`, onClick: vi.fn() },
      ],
    );
    await render(
      { docs: { 'a.pdf': { type: 'pdf' } } },
      {
        getRowMenuOptions,
      },
    );
    // The file's own menu is in its bar, not the title row.
    const menus = Array.from(
      container.querySelectorAll(
        'button[aria-label="settings.sources.menuAlt"]',
      ),
    );
    expect(menus).toHaveLength(1);
    expect(menus[0].closest('[data-testid="item-bar"]')).not.toBeNull();
  });

  const itemBar = () =>
    container.querySelector<HTMLElement>('[data-testid="item-bar"]');
  const openItemMenu = async () => {
    const trigger = itemBar()!.querySelector<HTMLButtonElement>(
      'button[aria-label="settings.sources.menuAlt"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      trigger.click();
    });
    return Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).map((el) => el.textContent);
  };
  const rowMenu = vi.fn(
    ({ defaultViewOption, name }: RowMenuContext): MenuOption[] => [
      defaultViewOption,
      { label: `open ${name}`, onClick: vi.fn() },
      {
        label: `delete ${name}`,
        onClick: vi.fn(),
        variant: 'destructive' as const,
      },
    ],
  );

  it('an open file gets a bar above its chunks: name, size, counts, its menu less View', async () => {
    state.chunks = [{ doc_id: 'c1', text: 'a', metadata: {} }];
    await render(NESTED, {
      getRowMenuOptions: rowMenu,
    });
    await openRow('readme.md');
    const bar = itemBar()!;
    expect(bar).not.toBeNull();
    expect(bar.textContent).toContain('readme.md');
    expect(bar.textContent).toContain('5 Bytes');
    expect(bar.textContent).toContain('settings.sources.chunkCount');
    expect(bar.textContent).toContain('settings.sources.item.tokens');
    // The bar sits above the chunk list.
    const search = Array.from(container.querySelectorAll('input')).pop()!;
    expect(
      bar.compareDocumentPosition(search) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(await openItemMenu()).toEqual([
      'settings.sources.details.action',
      'open readme.md',
      'delete readme.md',
    ]);
    state.chunks = [];
  });

  it('a file opened from the navigator gets the same bar', async () => {
    await render(NESTED, {
      getRowMenuOptions: rowMenu,
    });
    await act(async () => navItem('legal')!.click());
    await act(async () => navItem('2024')!.click());
    await act(async () => navItem('msa.pdf')!.click());
    expect(itemBar()?.textContent).toContain('msa.pdf');
    // The row menu gets the name inside its folder, as the table row does.
    expect(rowMenu).toHaveBeenLastCalledWith(
      expect.objectContaining({ name: 'msa.pdf', isFile: true }),
    );
  });

  it('the last item has no Delete; Details stays', async () => {
    const deleteOnly = vi.fn(
      ({ defaultViewOption }: RowMenuContext): MenuOption[] => [
        defaultViewOption,
        { label: 'delete', onClick: vi.fn(), variant: 'destructive' as const },
      ],
    );
    await render(
      { 'a.pdf': { type: 'pdf', size_bytes: 2048 } },
      {
        getRowMenuOptions: deleteOnly,
      },
    );
    expect(itemBar()?.textContent).toContain('a.pdf');
    expect(await openItemMenu()).toEqual(['settings.sources.details.action']);
    await act(async () => {
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });

    await render(
      { 'a.pdf': { type: 'pdf' } },
      {
        getRowMenuOptions: rowMenu,
      },
    );
    expect(await openItemMenu()).toEqual([
      'settings.sources.details.action',
      'open a.pdf',
    ]);
  });

  it.each([
    ['https://docs.x.io/Deploying/Air', 'https://docs.x.io/Deploying/Air'],
    // Only a web address is a link.
    ['javascript:alert(1)', null],
  ])(
    'a page bar names the page, says when it was fetched and links %s as %s',
    async (url, href) => {
      await render(
        {
          'air.md': {
            type: 'md',
            token_count: 40,
            url,
            display_name: 'Air-Gapped Deployment',
            fetched_at: new Date().toISOString(),
          },
        },
        { variant: 'pages' },
      );
      const bar = itemBar()!;
      expect(bar.textContent).toContain('Air-Gapped Deployment');
      expect(bar.textContent).toContain('settings.sources.website.fetchedAt');
      const link = bar.querySelector('a');
      expect(link?.getAttribute('href') ?? null).toBe(href);
      if (href) expect(link!.textContent).toContain('docs.x.io/Deploying/Air');
    },
  );

  it("the byline stays the source's while a file is open", async () => {
    const renderByline = vi.fn(() => 'source byline');
    await render(NESTED, {
      renderByline,
    });
    await openRow('readme.md');
    expect(container.textContent).toContain('source byline');
    for (const [context] of renderByline.mock.calls as unknown as [
      Record<string, unknown>,
    ][])
      expect(context).not.toHaveProperty('openFile');
  });

  it('puts the notice under the bar, above the chunks', async () => {
    await render(
      { 'a.pdf': { type: 'pdf' } },
      {
        chunksNotice: <p data-testid="notice">hand edits</p>,
      },
    );
    const notice = container.querySelector('[data-testid="notice"]')!;
    expect(notice.previousElementSibling).toBe(itemBar());
  });

  it('closes a file that a refresh no longer lists', async () => {
    const controllerRef = newControllerRef();
    await render(NESTED, { controllerRef });
    await openRow('readme.md');
    expect(itemBar()).not.toBeNull();
    state.structure = { legal: NESTED.legal, 'other.md': { type: 'md' } };
    await act(async () => {
      await controllerRef.current?.refreshDirectory();
    });
    expect(itemBar()).toBeNull();
    expect(container.querySelector('table')).not.toBeNull();
  });

  // The client shares an in-flight GET, so a refresh asked for while one is
  // out gets that read's answer, from before the second change.
  it('a refresh asked for while one is out reads again once it lands', async () => {
    const controllerRef = newControllerRef();
    const file = { type: 'md', size_bytes: 1, token_count: 1 };
    await render(
      { 'a.md': file, 'b.md': file, 'c.md': file, 'd.md': file },
      { controllerRef },
    );
    const getStructure = vi.mocked(userService.getDirectoryStructure);
    const original = getStructure.getMockImplementation()!;
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let gate: Promise<void> = held;
    let pending: Promise<Response> | null = null;
    getStructure.mockImplementation(() => {
      if (pending) return pending;
      // The server's tree when the request goes out.
      const structure = state.structure;
      pending = gate
        .then(() => ({
          json: async () => ({ directory_structure: structure }),
        }))
        .finally(() => {
          pending = null;
        }) as Promise<Response>;
      gate = Promise.resolve();
      return pending;
    });

    try {
      // One delete, its refresh held; a second delete before it lands.
      state.structure = { 'a.md': file, 'b.md': file, 'c.md': file };
      let first: Promise<boolean> | undefined;
      let second: Promise<boolean> | undefined;
      await act(async () => {
        first = controllerRef.current!.refreshDirectory();
      });
      state.structure = { 'a.md': file, 'b.md': file };
      await act(async () => {
        second = controllerRef.current!.refreshDirectory();
      });
      await act(async () => {
        release();
        await Promise.all([first, second]);
      });
      expect(rows()).toEqual(['a.md', 'b.md']);
    } finally {
      getStructure.mockImplementation(original);
    }
  });

  it('a refresh asked for while a failing one is out still reads again', async () => {
    const controllerRef = newControllerRef();
    const file = { type: 'md', size_bytes: 1, token_count: 1 };
    await render(
      { 'a.md': file, 'b.md': file, 'c.md': file },
      { controllerRef },
    );
    const getStructure = vi.mocked(userService.getDirectoryStructure);
    const readsBefore = getStructure.mock.calls.length;
    let fail: (reason: Error) => void = () => undefined;
    getStructure.mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          fail = reject;
        }),
    );
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});

    try {
      let first: Promise<boolean> | undefined;
      let second: Promise<boolean> | undefined;
      await act(async () => {
        first = controllerRef.current!.refreshDirectory();
      });
      state.structure = { 'a.md': file, 'b.md': file };
      await act(async () => {
        second = controllerRef.current!.refreshDirectory();
      });
      await act(async () => {
        fail(new Error('network'));
        await Promise.all([first, second]);
      });
      expect(rows()).toEqual(['a.md', 'b.md']);
      // The failed read, then one for the queued refresh: no loop.
      expect(getStructure.mock.calls.length - readsBefore).toBe(2);
    } finally {
      error.mockRestore();
    }
  });

  it('a refresh that drops the open folder steps up to the deepest one left', async () => {
    const controllerRef = newControllerRef();
    await render(
      {
        ...NESTED,
        'other.md': { type: 'md', size_bytes: 1, token_count: 1 },
      },
      { controllerRef },
    );
    await openRow('legal');
    await openRow('2024');
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'legal', '2024']);

    // The folder's last page was removed: the server lists neither folder.
    state.structure = {
      'readme.md': NESTED['readme.md'],
      'other.md': { type: 'md', size_bytes: 1, token_count: 1 },
    };
    await act(async () => {
      await controllerRef.current?.refreshDirectory();
    });
    expect(crumbs()).toEqual([SOURCES, 'Contracts']);
    expect(rows()).toContain('readme.md');

    // Only the inner folder went: its parent stays open.
    state.structure = {
      ...NESTED,
      'other.md': { type: 'md', size_bytes: 1, token_count: 1 },
    };
    await act(async () => {
      await controllerRef.current?.refreshDirectory();
    });
    await openRow('legal');
    await openRow('2024');
    state.structure = {
      legal: { 'kept.md': { type: 'md', size_bytes: 1, token_count: 1 } },
      'readme.md': NESTED['readme.md'],
    };
    await act(async () => {
      await controllerRef.current?.refreshDirectory();
    });
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'legal']);
  });

  it('reloadFile lists the open file again and closes its open chunk', async () => {
    const controllerRef = newControllerRef();
    state.chunks = [{ doc_id: 'c1', text: '# Rates', metadata: {} }];
    await render(NESTED, { controllerRef });
    await openRow('readme.md');
    await act(async () => tile()!.click());
    const listed = () =>
      vi
        .mocked(userService.getDocumentChunks)
        .mock.calls.filter((call) => call[4] === 'readme.md').length;
    const before = listed();

    // A change that didn't touch the open file: nothing to reload.
    await act(async () => controllerRef.current?.reloadFile(['legal/x.md']));
    await act(async () => controllerRef.current?.reloadFile([]));
    expect(listed()).toBe(before);

    state.chunks = [{ doc_id: 'c2', text: '# New rates', metadata: {} }];
    await act(async () =>
      controllerRef.current?.reloadFile(['legal/x.md', 'readme.md']),
    );
    expect(listed()).toBe(before + 1);
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'readme.md']);
    expect(tile()?.textContent).toContain('New rates');

    // A change that doesn't say what it touched may have changed any file.
    await act(async () => controllerRef.current?.reloadFile());
    expect(listed()).toBe(before + 2);
  });

  it('canEdit false reaches the chunk list: no Add chunk', async () => {
    await render({ 'report.pdf': { type: 'pdf' } }, { canEdit: false });
    expect(chunkListOpen()).toBe(true);
    expect(container.textContent).not.toContain('settings.sources.addChunk');
  });

  it('an editable tree keeps Add chunk on the chunk list', async () => {
    await render({ 'report.pdf': { type: 'pdf' } });
    expect(container.textContent).toContain('settings.sources.addChunk');
  });

  it('a failed load says so and retries', async () => {
    const getDirectoryStructure = vi.mocked(userService.getDirectoryStructure);
    getDirectoryStructure.mockImplementationOnce(async () => {
      throw new Error('offline');
    });
    await render(NESTED);
    expect(container.textContent).toContain('settings.sources.filesLoadError');
    const retry = Array.from(container.querySelectorAll('button')).find(
      (el) => el.textContent === 'retry',
    )!;
    await act(async () => retry.click());
    expect(container.textContent).not.toContain(
      'settings.sources.filesLoadError',
    );
    expect(rows()).toEqual(['legal', 'readme.md']);
  });

  it('unmounting clears the crumbs it reported', async () => {
    const onCrumbsChange = vi.fn();
    await render(NESTED, { embedded: true, onCrumbsChange });
    expect(onCrumbsChange.mock.lastCall![0]).toHaveLength(1);
    await act(async () => root.unmount());
    expect(onCrumbsChange.mock.lastCall![0]).toEqual([]);
    root = createRoot(container);
  });

  it('a crumb step keeps focus in the header, on the new current crumb', async () => {
    await render(NESTED);
    await openRow('legal');
    await openRow('2024');
    const link = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        '[data-slot="breadcrumb-link"]',
      ),
    ).find((el) => el.textContent === 'legal')!;
    link.focus();
    await act(async () => link.click());
    const current = container.querySelector('[data-slot="breadcrumb-page"]')!;
    expect(current.textContent).toBe('legal');
    expect(document.activeElement).toBe(current);
  });

  it('embedded: no Sources crumb, badge or byline', async () => {
    await render(NESTED, { embedded: true, badge: <span>BADGE</span> });
    expect(crumbs()).toEqual(['Contracts']);
    expect(container.textContent).not.toContain('BADGE');
    expect(container.textContent).not.toContain('settings.sources.filesByline');
    expect(container.textContent).toContain('Add file');
  });

  it('embedded with an actions slot: no row of its own, actions in the slot', async () => {
    const slot = document.createElement('div');
    document.body.appendChild(slot);
    const onCrumbsChange = vi.fn();
    await render(NESTED, {
      embedded: true,
      actionsTarget: slot,
      onCrumbsChange,
    });
    expect(container.querySelector('[data-slot="breadcrumb"]')).toBeNull();
    expect(container.textContent).not.toContain('Add file');
    expect(slot.textContent).toContain('Add file');
    slot.remove();

    // The host draws the crumbs: the tree reports where it is.
    const labels = () =>
      (
        onCrumbsChange.mock.lastCall![0] as {
          label: string;
          onSelect?: () => void;
        }[]
      ).map((crumb) => crumb.label);
    expect(labels()).toEqual(['Contracts']);
    await openRow('legal');
    expect(labels()).toEqual(['Contracts', 'legal']);
    await act(async () => onCrumbsChange.mock.lastCall![0][0].onSelect());
    expect(labels()).toEqual(['Contracts']);
  });

  it('initialPath opens a nested file by its name, and again when it changes', async () => {
    await render(NESTED, { initialPath: 'msa.pdf' });
    expect(crumbs()).toEqual([
      SOURCES,
      'Contracts',
      'legal',
      '2024',
      'msa.pdf',
    ]);
    expect(chunkListOpen()).toBe(true);
    expect(navItem('msa.pdf')!.getAttribute('data-checked')).not.toBeNull();

    await render(NESTED, { initialPath: 'readme.md' });
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'readme.md']);
  });

  it('initialPath matches a full path or a display name', async () => {
    const structure = {
      docs: {
        'x_1.docx': { type: 'docx', display_name: 'Carrier profile.docx' },
      },
      'y.md': { type: 'md' },
    };
    await render(structure, { initialPath: 'Carrier profile.docx' });
    expect(crumbs()).toEqual([
      SOURCES,
      'Contracts',
      'docs',
      'Carrier profile.docx',
    ]);

    await render(structure, { initialPath: 'y.md' });
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'y.md']);
  });

  it('an initialPath not in the tree yet opens once a reload has it', async () => {
    const controllerRef = newControllerRef();
    await render(NESTED, { initialPath: 'new.pdf', controllerRef });
    expect(chunkListOpen()).toBe(false);
    state.structure = { ...NESTED, 'new.pdf': { type: 'pdf' } };
    await act(async () => {
      await controllerRef.current?.refreshDirectory();
    });
    expect(crumbs()).toEqual([SOURCES, 'Contracts', 'new.pdf']);
  });

  it('a linked chunk opens in its file, and only the first time', async () => {
    state.chunks = [
      { doc_id: 'c1', text: 'Scope', metadata: {} },
      { doc_id: 'c2', text: 'Liability cap', metadata: {} },
    ];
    await render(NESTED, {
      initialPath: 'msa.pdf',
      linkedChunk: { id: 'c2', search: 'Liability', path: 'msa.pdf' },
    });
    // The file's chunk list searched for it, with that chunk open.
    const calls = vi.mocked(userService.getDocumentChunks).mock.calls;
    expect(calls.at(-1)?.[4]).toBe('legal/2024/msa.pdf');
    expect(calls.at(-1)?.[5]).toBe('Liability');
    expect(crumbs().at(-1)).toContain('settings.sources.chunkCrumb');
    expect(container.textContent).toContain('Liability cap');

    // Leaving the file drops the link: opening it again lists its chunks.
    await clickCrumb('Contracts');
    await openRow('legal');
    await openRow('2024');
    await openRow('msa.pdf');
    expect(chunkListOpen()).toBe(true);
    expect(
      vi.mocked(userService.getDocumentChunks).mock.calls.at(-1)?.[5],
    ).toBe('');
  });

  it('an unknown initialPath leaves the root open', async () => {
    await render(NESTED, { initialPath: 'missing.pdf' });
    expect(crumbs()).toEqual([SOURCES, 'Contracts']);
    expect(chunkListOpen()).toBe(false);
  });

  // Numbers read down a column: size and tokens are right-aligned with
  // tabular figures in either column order, headers included.
  it.each(['size-first', 'tokens-first'] as const)(
    'right-aligns the numeric columns (%s)',
    async (columnOrder) => {
      await render(NESTED, { columnOrder });
      const headers = Array.from(container.querySelectorAll('thead th'));
      [1, 2].forEach((index) =>
        expect(headers[index].className).toContain('text-right'),
      );
      const row = Array.from(container.querySelectorAll('tbody tr')).find(
        (tr) => tr.querySelector('td')?.textContent?.trim() === 'readme.md',
      )!;
      const cells = Array.from(row.querySelectorAll('td'));
      [1, 2].forEach((index) => {
        expect(cells[index].className).toContain('text-right');
        expect(cells[index].className).toContain('tabular-nums');
      });
    },
  );
});
