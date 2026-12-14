import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';

/** Like i18next: an interpolated value is HTML-escaped unless the call turns escaping off. */
const interpolated = (opts: Record<string, unknown>, name: string) => {
  const value = String(opts[name]);
  const escape = (opts.interpolation as { escapeValue?: boolean } | undefined)
    ?.escapeValue;
  return escape === false
    ? value
    : value.replace(/&/g, '&amp;').replace(/\//g, '&#x2F;');
};

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (opts && key === 'settings.sources.wiki.byline')
        return `${opts.pages} pages · ${opts.tokens} tokens`;
      if (opts && key === 'settings.sources.wiki.stamp.editedBy')
        return `Edited by ${interpolated(opts, 'who')}`;
      return key;
    },
  }),
  Trans: ({ i18nKey }: { i18nKey: string }) => i18nKey,
}));

const auth = vi.hoisted(() => ({ token: null as string | null }));

vi.mock('react-redux', () => ({
  useSelector: () => auth.token,
  useDispatch: () => vi.fn(),
}));

vi.mock('../hooks', () => ({
  useDarkTheme: () => [false],
  useDebouncedValue: (value: unknown) => value,
  useLoaderState: (initial: boolean) => useState(initial),
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
  useOutsideAlerter: () => undefined,
}));

const PAGES = [
  { path: 'company/meeting-types.md', title: null, token_count: 1000 },
  { path: 'index.md', title: null, token_count: 200 },
  { path: 'company/async_by-default.md', title: null, token_count: 34 },
];

const ok = (body: unknown) => ({
  ok: true,
  status: 200,
  json: async () => body,
});

vi.mock('../api/services/userService', () => ({
  default: {
    getWikiPages: vi.fn(),
    getWikiPage: vi.fn(),
    updateWikiPage: vi.fn(),
    getWikiRevisions: vi.fn(),
    getWikiRevision: vi.fn(),
    restoreWikiRevision: vi.fn(),
    getDeletedWikiPages: vi.fn(),
  },
}));

import i18next from 'i18next';

import userService from '../api/services/userService';
import { TooltipProvider } from './ui/tooltip';
import WikiViewer from './WikiViewer';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const service = userService as unknown as {
  getWikiPages: ReturnType<typeof vi.fn>;
  getWikiPage: ReturnType<typeof vi.fn>;
  updateWikiPage: ReturnType<typeof vi.fn>;
  getWikiRevisions: ReturnType<typeof vi.fn>;
  getWikiRevision: ReturnType<typeof vi.fn>;
  restoreWikiRevision: ReturnType<typeof vi.fn>;
  getDeletedWikiPages: ReturnType<typeof vi.fn>;
};

describe('WikiViewer', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    auth.token = null;
    service.getWikiPages.mockReset();
    service.getWikiPage.mockReset();
    service.updateWikiPage.mockReset();
    service.getWikiRevisions.mockReset();
    service.getWikiRevision.mockReset();
    service.restoreWikiRevision.mockReset();
    service.getDeletedWikiPages.mockReset();
    service.getWikiPages.mockResolvedValue(ok({ pages: PAGES }));
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      ok({ page: { path, content: '# Hello\n\nBody text', version: 1 } }),
    );
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = async (
    canEdit = false,
    initialPath?: string,
    header: Partial<React.ComponentProps<typeof WikiViewer>> = {},
  ) => {
    await act(async () => {
      root.render(
        <TooltipProvider>
          <WikiViewer
            docId="doc"
            sourceName="Handbook"
            canEdit={canEdit}
            onBackToDocuments={vi.fn()}
            initialPath={initialPath}
            {...header}
          />
        </TooltipProvider>,
      );
    });
  };

  const buttonByText = (text: string) =>
    Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === text,
    );

  const sheet = () =>
    document.body.querySelector<HTMLElement>('[data-slot="sheet-content"]');

  const editor = () =>
    sheet()?.querySelector<HTMLTextAreaElement>('textarea') ?? null;

  const typeDraft = async (value: string) => {
    const field = editor()!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLTextAreaElement.prototype,
      'value',
    )!.set!;
    await act(async () => {
      setter.call(field, value);
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };

  const openEditor = async () => {
    await act(async () => buttonByText('settings.sources.wiki.edit')!.click());
  };

  const save = async () => {
    await act(async () => buttonByText('settings.sources.wiki.save')!.click());
  };

  // Bugs row 8: the app language's separators, not the browser's.
  it('formats the byline counts in the app language', async () => {
    const language = i18next.language;
    i18next.language = 'de';
    try {
      await render();
      expect(container.textContent).toContain('3 pages · 1.234 tokens');
    } finally {
      i18next.language = language;
    }
  });

  it("puts the source's menu last in the title row", async () => {
    await render(false, undefined, {
      headerAction: <button type="button">retrieval</button>,
      headerMenu: <button type="button">source menu</button>,
    });
    const menu = buttonByText('source menu')!;
    expect(menu.previousElementSibling?.textContent).toBe('retrieval');
    expect(menu.nextElementSibling).toBeNull();
  });

  it('renders the living wiki badge and the page and token counts', async () => {
    await render();
    const text = container.textContent ?? '';
    expect(text).toContain('Handbook');
    expect(text).toContain('settings.sources.wiki.badge');
    expect(text).toContain(
      `3 pages · ${(1234).toLocaleString()} tokens · settings.sources.wiki.explainer`,
    );
    expect(text).not.toContain('settings.sources.wiki.livingTitle');
  });

  it('uses the editable explainer when the wiki can be edited', async () => {
    await render(true);
    expect(container.textContent).toContain(
      'settings.sources.wiki.explainerEditable',
    );
  });

  it('groups pages under their folder with readable labels', async () => {
    await render();
    const nav = container.querySelector(
      'nav[aria-label="settings.sources.wiki.pagesTitle"]',
    )!;
    const text = nav.textContent ?? '';
    expect(text).toContain('settings.sources.wiki.home');
    expect(text).toContain('company');
    expect(text).toContain('Meeting types');
    expect(text).toContain('Async by default');
    // The home page leads, before the folder group.
    expect(text.indexOf('settings.sources.wiki.home')).toBeLessThan(
      text.indexOf('company'),
    );
    // The first page in the list opens, its path in the reader meta.
    expect(service.getWikiPage).toHaveBeenCalledWith(
      'doc',
      'company/meeting-types.md',
      null,
    );
    expect(container.textContent).toContain('Body text');
  });

  it('opens the page a citation names instead of the first one', async () => {
    await render(false, '/company/async_by-default.md');
    expect(service.getWikiPage).toHaveBeenLastCalledWith(
      'doc',
      'company/async_by-default.md',
      null,
    );
  });

  it("matches the cited page against the API's slash-prefixed paths", async () => {
    service.getWikiPages.mockResolvedValue(
      ok({ pages: PAGES.map((p) => ({ ...p, path: `/${p.path}` })) }),
    );
    await render(false, 'company/async_by-default.md');
    expect(service.getWikiPage.mock.calls.at(-1)?.[1]).toBe(
      '/company/async_by-default.md',
    );
  });

  it('opens a page another page links to, in place', async () => {
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      ok({
        page: {
          path,
          content:
            'See [async](async_by-default.md), [gone](/company/gone.md) and [web](https://arc53.com).',
          version: 1,
        },
      }),
    );
    await render(false, 'company/meeting-types.md');
    const body = container.querySelector('[data-slot="card"]') ?? container;
    // A missing page reads as text; a web link stays a new-tab link.
    expect(body.textContent).toContain('gone');
    expect(
      [...container.querySelectorAll('a')].find(
        (a) => a.textContent === 'gone',
      ),
    ).toBeUndefined();
    expect(
      container
        .querySelector('a[href="https://arc53.com"]')
        ?.getAttribute('target'),
    ).toBe('_blank');

    await act(async () => buttonByText('async')!.click());
    expect(service.getWikiPage.mock.calls.at(-1)?.[1]).toBe(
      'company/async_by-default.md',
    );
  });

  it('opens the first page when the cited one is gone', async () => {
    await render(false, 'company/removed.md');
    expect(service.getWikiPage.mock.calls.at(-1)?.[1]).toBe(PAGES[0].path);
  });

  it('hides Edit without canEdit', async () => {
    await render(false);
    expect(buttonByText('settings.sources.wiki.edit')).toBeUndefined();
    expect(sheet()).toBeNull();
  });

  // The chunk reader's actions: Edit, then the toolbar ⋯ with Copy text. A
  // viewer who can't edit still gets the menu.
  it('puts a toolbar ⋯ menu after Edit, for editors and viewers alike', async () => {
    const menu = () =>
      container.querySelector<HTMLButtonElement>(
        'button[aria-label="settings.sources.menuAlt"]',
      );
    await render(true);
    const edit = buttonByText('settings.sources.wiki.edit')!;
    expect(menu()).not.toBeNull();
    expect(
      edit.compareDocumentPosition(menu()!) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    await render(false);
    expect(menu()).not.toBeNull();
  });

  const openReaderMenuItem = async (label: string) => {
    const trigger = container.querySelector<HTMLButtonElement>(
      'button[aria-label="settings.sources.menuAlt"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      trigger.click();
    });
    const item = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === label);
    expect(item).toBeTruthy();
    await act(async () => item!.click());
  };

  // M09: history sits in the reader's ⋯ for viewers too; a restore reloads the page.
  it('opens the page history from the reader ⋯ and reloads the page after a restore', async () => {
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      ok({ page: { id: 'p1', path, content: 'now', version: 2 } }),
    );
    service.getWikiRevisions.mockResolvedValue(
      ok({
        revisions: [
          {
            id: 'r2',
            page_id: 'p1',
            path: 'index.md',
            version: 2,
            action: 'edit',
          },
          {
            id: 'r1',
            page_id: 'p1',
            path: 'index.md',
            version: 1,
            action: 'create',
          },
        ],
      }),
    );
    service.getWikiRevision.mockResolvedValue(
      ok({ revision: { id: 'r1', content: 'before' } }),
    );
    service.restoreWikiRevision.mockResolvedValue(
      ok({ page: { id: 'p1', path: 'index.md', version: 3 } }),
    );
    await render(true, 'index.md');
    await openReaderMenuItem('settings.sources.wiki.history.menu');
    expect(service.getWikiRevisions).toHaveBeenCalledWith(
      'doc',
      { pageId: 'p1' },
      null,
    );
    const rows = document.body.querySelectorAll<HTMLButtonElement>(
      '[data-slot="list-row"] button',
    );
    expect(rows).toHaveLength(2);
    const loads = service.getWikiPage.mock.calls.length;
    await act(async () => rows[1].click());
    await act(async () =>
      buttonByText('settings.sources.wiki.history.restore')!.click(),
    );
    await act(async () =>
      buttonByText('settings.sources.wiki.history.confirmSubmit')!.click(),
    );
    expect(service.restoreWikiRevision).toHaveBeenCalledWith(
      'doc',
      'r1',
      { expected_version: 2 },
      null,
    );
    expect(service.getWikiPage.mock.calls.length).toBeGreaterThan(loads);
  });

  it('reloads the open page when a restore from the deleted pages brings back its own path', async () => {
    let text = 'stale text';
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      ok({ page: { id: 'p1', path, content: text, version: 2 } }),
    );
    service.getDeletedWikiPages.mockResolvedValue(
      ok({
        pages: [
          {
            id: 't1',
            page_id: 'p1',
            path: 'index.md',
            version: 4,
            action: 'delete',
          },
        ],
      }),
    );
    service.getWikiRevision.mockResolvedValue(
      ok({ revision: { id: 't1', content: 'restored text' } }),
    );
    service.restoreWikiRevision.mockImplementation(async () => {
      text = 'restored text';
      return ok({ page: { id: 'p1', path: 'index.md', version: 5 } });
    });
    await render(true, 'index.md');
    expect(container.textContent).toContain('stale text');
    await openReaderMenuItem('settings.sources.wiki.history.deletedMenu');
    const row = document.body.querySelector<HTMLButtonElement>(
      '[data-slot="list-row"] button',
    );
    await act(async () => row!.click());
    await act(async () =>
      buttonByText('settings.sources.wiki.history.restore')!.click(),
    );
    await act(async () =>
      buttonByText('settings.sources.wiki.history.confirmSubmit')!.click(),
    );
    expect(container.textContent).toContain('restored text');
    expect(container.textContent).not.toContain('stale text');
  });

  const restoreVersion = async (rowIndex?: number) => {
    if (rowIndex !== undefined) {
      const rows = document.body.querySelectorAll<HTMLButtonElement>(
        '[data-slot="list-row"] button',
      );
      await act(async () => rows[rowIndex].click());
    }
    await act(async () =>
      buttonByText('settings.sources.wiki.history.restore')!.click(),
    );
    await act(async () =>
      buttonByText('settings.sources.wiki.history.confirmSubmit')!.click(),
    );
  };

  const HISTORY = {
    revisions: [
      { id: 'r3', page_id: 'p1', path: 'index.md', version: 3, action: 'edit' },
      { id: 'r2', page_id: 'p1', path: 'index.md', version: 2, action: 'edit' },
      { id: 'r1', page_id: 'p1', path: 'index.md', version: 1, action: 'edit' },
    ],
  };

  const stale = { ok: false, status: 409, json: async () => ({}) };

  it('reloads the page after a stale restore, compares against its latest text, and restores with its new version', async () => {
    let served = { id: 'p1', path: 'index.md', content: 'v2 text', version: 2 };
    service.getWikiPage.mockImplementation(async () => ok({ page: served }));
    service.getWikiRevisions.mockResolvedValue(ok(HISTORY));
    service.getWikiRevision.mockResolvedValue(
      ok({ revision: { id: 'r1', content: 'v1 text' } }),
    );
    service.restoreWikiRevision
      .mockResolvedValueOnce(stale)
      .mockResolvedValueOnce(
        ok({ page: { id: 'p1', path: 'index.md', version: 4 } }),
      );
    await render(true, 'index.md');
    // An agent writes v3 after the reader loaded v2.
    served = { id: 'p1', path: 'index.md', content: 'v3 text', version: 3 };
    await openReaderMenuItem('settings.sources.wiki.history.menu');
    await restoreVersion(2);

    expect(container.textContent).toContain('v3 text');
    expect(document.body.textContent).toContain(
      'settings.sources.wiki.history.pageChanged',
    );
    expect(service.getWikiRevisions).toHaveBeenCalledTimes(2);
    const diff = document.body.querySelector(
      '[data-testid="wiki-version-diff"]',
    );
    expect(diff?.querySelector('ins')?.textContent).toContain('v3');
    expect(
      buttonByText('settings.sources.wiki.history.confirmSubmit'),
    ).toBeUndefined();

    await restoreVersion();
    expect(service.restoreWikiRevision.mock.calls.map((c) => c[2])).toEqual([
      { expected_version: 2 },
      { expected_version: 3 },
    ]);
  });

  it('says a page deleted since it was read, shows the version text, and restores it as a deleted page', async () => {
    let exists = true;
    let content = 'v3 text';
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      exists
        ? ok({ page: { id: 'p1', path, content, version: 3 } })
        : { ok: false, status: 404, json: async () => ({}) },
    );
    service.getWikiRevisions.mockResolvedValue(ok(HISTORY));
    service.getWikiRevision.mockResolvedValue(
      ok({ revision: { id: 'r1', content: 'v1 text' } }),
    );
    service.restoreWikiRevision
      .mockResolvedValueOnce(stale)
      .mockImplementationOnce(async () => {
        exists = true;
        content = 'v1 text';
        return ok({ page: { id: 'p1', path: 'index.md', version: 5 } });
      });
    await render(true, 'index.md');
    exists = false;
    await openReaderMenuItem('settings.sources.wiki.history.menu');
    await restoreVersion(2);

    expect(document.body.textContent).toContain(
      'settings.sources.wiki.history.pageDeleted',
    );
    expect(
      document.body.querySelector('[data-testid="wiki-version-diff"]'),
    ).toBeNull();
    expect(
      document.body.querySelector('[data-testid="wiki-version-text"]')
        ?.textContent,
    ).toBe('v1 text');

    await restoreVersion();
    expect(service.restoreWikiRevision.mock.calls.map((c) => c[2])).toEqual([
      { expected_version: 3 },
      { expected_version: 0 },
    ]);
    expect(container.textContent).toContain('v1 text');
    expect(container.textContent).not.toContain('v3 text');
    expect(container.textContent).not.toContain(
      'settings.sources.wiki.pageLoadFailed',
    );
  });

  it('reads the version shown again after a stale restore, so the retry restores the text on screen', async () => {
    let exists = true;
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      exists
        ? ok({ page: { id: 'p1', path, content: 'v3 text', version: 3 } })
        : { ok: false, status: 404, json: async () => ({}) },
    );
    service.getWikiRevisions.mockResolvedValue(ok(HISTORY));
    // The version's text changed under the reader (its revision was folded).
    service.getWikiRevision
      .mockResolvedValueOnce(ok({ revision: { id: 'r1', content: 'v1 text' } }))
      .mockResolvedValue(ok({ revision: { id: 'r1', content: 'v1 later' } }));
    service.restoreWikiRevision.mockResolvedValue(stale);
    await render(true, 'index.md');
    exists = false;
    await openReaderMenuItem('settings.sources.wiki.history.menu');
    await restoreVersion(2);

    expect(service.getWikiRevision).toHaveBeenCalledTimes(2);
    expect(
      document.body.querySelector('[data-testid="wiki-version-text"]')
        ?.textContent,
    ).toBe('v1 later');
  });

  it('follows a page renamed since it was read, rather than restoring it as a deleted page', async () => {
    let renamed = false;
    service.getWikiPages.mockImplementation(async () =>
      ok({
        pages: [
          {
            id: 'p1',
            path: renamed ? 'renamed.md' : 'old.md',
            title: null,
            token_count: 1,
          },
          { id: 'p9', path: 'index.md', title: null, token_count: 1 },
        ],
      }),
    );
    service.getWikiPage.mockImplementation(
      async (_id: string, path: string) => {
        if (path === 'old.md') {
          return renamed
            ? { ok: false, status: 404, json: async () => ({}) }
            : ok({
                page: { id: 'p1', path, content: 'v2 text', version: 2 },
              });
        }
        if (path === 'renamed.md') {
          return ok({
            page: { id: 'p1', path, content: 'v3 text', version: 3 },
          });
        }
        return ok({ page: { id: 'p9', path, content: 'home', version: 1 } });
      },
    );
    service.getWikiRevisions.mockResolvedValue(ok(HISTORY));
    service.getWikiRevision.mockResolvedValue(
      ok({ revision: { id: 'r1', content: 'v1 text' } }),
    );
    service.restoreWikiRevision
      .mockResolvedValueOnce(stale)
      .mockResolvedValueOnce(
        ok({ page: { id: 'p1', path: 'renamed.md', version: 4 } }),
      );
    await render(true, 'old.md');
    // Another editor renames the page after the reader loaded it.
    renamed = true;
    await openReaderMenuItem('settings.sources.wiki.history.menu');
    await restoreVersion(2);

    expect(document.body.textContent).not.toContain(
      'settings.sources.wiki.history.pageDeleted',
    );
    expect(document.body.textContent).toContain(
      'settings.sources.wiki.history.pageChanged',
    );
    expect(container.textContent).toContain('renamed.md');
    expect(container.textContent).toContain('v3 text');

    await restoreVersion();
    expect(service.restoreWikiRevision.mock.calls.map((c) => c[2])).toEqual([
      { expected_version: 2 },
      { expected_version: 3 },
    ]);
  });

  it('keeps a late reload of a stale page off the page opened meanwhile', async () => {
    let release: (response: unknown) => void = () => {};
    let homeLoads = 0;
    service.getWikiPage.mockImplementation(
      async (_id: string, path: string) => {
        if (path !== 'index.md') {
          return ok({
            page: { id: 'p2', path, content: 'other page', version: 7 },
          });
        }
        homeLoads += 1;
        if (homeLoads === 1) {
          return ok({
            page: { id: 'p1', path, content: 'v2 text', version: 2 },
          });
        }
        return new Promise((resolve) => {
          release = resolve;
        });
      },
    );
    service.getWikiRevisions.mockResolvedValue(ok(HISTORY));
    service.getWikiRevision.mockResolvedValue(
      ok({ revision: { id: 'r1', content: 'v1 text' } }),
    );
    service.restoreWikiRevision.mockResolvedValue(stale);
    await render(true, 'index.md');
    await openReaderMenuItem('settings.sources.wiki.history.menu');
    await restoreVersion(2);
    // The reload of the stale page is still out when another page is opened.
    const other = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="command-item"]'),
    ).find((el) => el.textContent?.includes('Meeting types'))!;
    await act(async () => other.click());
    expect(container.textContent).toContain('other page');
    await act(async () =>
      release(
        ok({ page: { id: 'p1', path: 'index.md', content: 'v3', version: 3 } }),
      ),
    );

    expect(container.textContent).toContain('company/meeting-types.md');
    expect(container.textContent).toContain('other page');
    expect(container.textContent).not.toContain('v3');
  });

  it('opens a deleted page restored at an older path there, and reloads the page list', async () => {
    let restored = false;
    service.getWikiPages.mockImplementation(async () =>
      ok({
        pages: [
          { path: restored ? 'old.md' : 'new.md', title: null, token_count: 1 },
          { path: 'index.md', title: null, token_count: 1 },
        ],
      }),
    );
    let exists = true;
    service.getWikiPage.mockImplementation(
      async (_id: string, path: string) => {
        if (path === 'new.md') {
          return exists
            ? ok({
                page: { id: 'p1', path, content: 'renamed text', version: 3 },
              })
            : { ok: false, status: 404, json: async () => ({}) };
        }
        if (path === 'old.md') {
          return ok({
            page: { id: 'p1', path, content: 'old text', version: 5 },
          });
        }
        return ok({ page: { id: 'p9', path, content: 'home', version: 1 } });
      },
    );
    service.getWikiRevisions.mockResolvedValue(
      ok({
        revisions: [
          {
            id: 'r3',
            page_id: 'p1',
            path: 'new.md',
            version: 3,
            action: 'rename',
          },
          {
            id: 'r2',
            page_id: 'p1',
            path: 'old.md',
            version: 2,
            action: 'edit',
          },
        ],
      }),
    );
    service.getWikiRevision.mockResolvedValue(
      ok({ revision: { id: 'r2', content: 'old text' } }),
    );
    service.restoreWikiRevision
      .mockResolvedValueOnce(stale)
      .mockImplementationOnce(async () => {
        restored = true;
        return ok({ page: { id: 'p1', path: 'old.md', version: 5 } });
      });
    await render(true, 'new.md');
    exists = false;
    await openReaderMenuItem('settings.sources.wiki.history.menu');
    await restoreVersion(1);
    // The stale restore looked the page up in the list (gone, not renamed).
    const lists = service.getWikiPages.mock.calls.length;
    await restoreVersion();

    expect(service.restoreWikiRevision.mock.calls[1][2]).toEqual({
      expected_version: 0,
    });
    expect(service.getWikiPages).toHaveBeenCalledTimes(lists + 1);
    expect(service.getWikiPage.mock.calls.at(-1)?.[1]).toBe('old.md');
    expect(container.textContent).toContain('old text');
    expect(container.textContent).not.toContain(
      'settings.sources.wiki.pageLoadFailed',
    );
  });

  it('reaches the deleted pages from an empty wiki', async () => {
    service.getWikiPages.mockResolvedValue(ok({ pages: [] }));
    service.getDeletedWikiPages.mockResolvedValue(ok({ pages: [] }));
    await render(true);
    await act(async () =>
      buttonByText('settings.sources.wiki.history.deletedMenu')!.click(),
    );
    expect(service.getDeletedWikiPages).toHaveBeenCalledWith(
      'doc',
      { limit: 50 },
      null,
    );
    expect(document.body.textContent).toContain(
      'settings.sources.wiki.history.deletedEmpty',
    );
  });

  // The deleted pages are for editors: the API refuses them to a viewer.
  it("keeps the deleted pages out of a viewer's reader ⋯", async () => {
    const menuItems = async () => {
      const trigger = container.querySelector<HTMLButtonElement>(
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
    await render(false, 'index.md');
    const items = await menuItems();
    expect(items).toContain('settings.sources.wiki.history.menu');
    expect(items).not.toContain('settings.sources.wiki.history.deletedMenu');
  });

  it('offers no deleted pages to a viewer of an empty wiki', async () => {
    service.getWikiPages.mockResolvedValue(ok({ pages: [] }));
    await render(false);
    expect(container.textContent).toContain('settings.sources.wiki.empty');
    expect(
      buttonByText('settings.sources.wiki.history.deletedMenu'),
    ).toBeUndefined();
    expect(service.getDeletedWikiPages).not.toHaveBeenCalled();
  });

  it('renders the page body as markdown through SourceMarkdown, tables included', async () => {
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      ok({
        page: {
          path,
          content: '# Hello\n\n| Name | Role |\n| --- | --- |\n| Ana | Lead |',
          version: 1,
        },
      }),
    );
    await render();
    const table = container.querySelector('table');
    expect(table).not.toBeNull();
    expect(table?.textContent).toContain('Ana');
    expect(container.querySelector('h1, h2, h3')?.textContent).toBe('Hello');
    expect(container.querySelector('textarea')).toBeNull();
  });

  it('opens the edit drawer with the page content as the draft', async () => {
    await render(true);
    expect(sheet()).toBeNull();
    await openEditor();
    expect(sheet()).not.toBeNull();
    expect(sheet()!.textContent).toContain('settings.sources.wiki.editTitle');
    expect(sheet()!.textContent).toContain('company/meeting-types.md');
    expect(editor()?.value).toBe('# Hello\n\nBody text');
    // The path is the drawer's description; the field is named by a label.
    expect(editor()?.getAttribute('aria-label')).toBe('modals.chunk.bodyText');
    // The panel itself never swaps to an editor.
    expect(container.querySelector('textarea')).toBeNull();
  });

  it('closes the drawer and shows the new content when the save succeeds', async () => {
    service.updateWikiPage.mockResolvedValue(
      ok({
        page: {
          path: 'company/meeting-types.md',
          content: '# Hello\n\nNew body',
          version: 2,
        },
      }),
    );
    await render(true);
    await openEditor();
    await typeDraft('# Hello\n\nNew body');
    await save();
    expect(service.updateWikiPage).toHaveBeenCalled();
    expect(sheet()).toBeNull();
    expect(container.textContent).toContain('New body');
    expect(container.textContent).not.toContain('Body text');
  });

  it('a token refresh keeps the open drawer and its draft', async () => {
    auth.token = 'old';
    await render(true);
    await openEditor();
    await typeDraft('# Hello\n\nHalf-written');
    service.getWikiPages.mockClear();
    service.getWikiPage.mockClear();
    // SSE 401 recovery dispatches a fresh token for the same user.
    auth.token = 'new';
    await render(true);
    expect(sheet()).not.toBeNull();
    expect(editor()?.value).toBe('# Hello\n\nHalf-written');
    expect(service.getWikiPage).not.toHaveBeenCalled();
    expect(service.getWikiPages).not.toHaveBeenCalled();
    // Later requests carry the fresh token.
    service.updateWikiPage.mockResolvedValue(ok({ page: null }));
    await save();
    expect(service.updateWikiPage.mock.calls[0]).toContain('new');
  });

  it('a saved page updates the byline token total', async () => {
    service.updateWikiPage.mockResolvedValue(
      ok({
        page: {
          path: 'company/meeting-types.md',
          content: '# Hello\n\nLonger body',
          token_count: 1500,
          version: 2,
        },
      }),
    );
    await render(true);
    await openEditor();
    await typeDraft('# Hello\n\nLonger body');
    await save();
    expect(container.textContent).toContain(
      `3 pages · ${(1734).toLocaleString()} tokens`,
    );
  });

  it('keeps the drawer open with a warning and the draft when the save conflicts', async () => {
    service.updateWikiPage.mockResolvedValue({
      ok: false,
      status: 409,
      json: async () => ({}),
    });
    await render(true);
    await openEditor();
    await typeDraft('My edit');
    await save();
    expect(sheet()).not.toBeNull();
    const alert = sheet()!.querySelector('[data-slot="alert"]');
    expect(alert?.getAttribute('data-variant')).toBe('warning');
    expect(alert?.textContent).toContain('settings.sources.wiki.conflict');
    expect(editor()?.value).toBe('My edit');
  });

  it('says the page was deleted, keeps the draft, and saves it again as a new page', async () => {
    service.updateWikiPage.mockResolvedValue({
      ok: false,
      status: 409,
      json: async () => ({}),
    });
    await render(true);
    await openEditor();
    service.getWikiPage.mockResolvedValue({
      ok: false,
      status: 404,
      json: async () => ({ success: false, message: 'Page not found' }),
    });
    await typeDraft('My edit');
    await save();
    expect(sheet()).not.toBeNull();
    const alert = sheet()!.querySelector('[data-slot="alert"]');
    expect(alert?.getAttribute('data-variant')).toBe('warning');
    expect(alert?.textContent).toContain('settings.sources.wiki.deleted');
    expect(editor()?.value).toBe('My edit');
    expect(service.updateWikiPage.mock.calls[0][1].expected_version).toBe(1);
    // The page has no version now; neither the stamp nor the drawer shows one.
    expect(document.body.textContent).not.toContain(
      'settings.sources.wiki.stamp.version',
    );

    service.updateWikiPage.mockResolvedValue(
      ok({ page: { path: 'company/meeting-types.md', version: 1 } }),
    );
    await save();
    // 0 asks to create the page only, never to replace one.
    expect(service.updateWikiPage.mock.calls[1][1].expected_version).toBe(0);
    expect(sheet()).toBeNull();
  });

  it('follows a page renamed while it was edited, rather than saving the draft as a new page at the old path', async () => {
    let renamed = false;
    service.getWikiPages.mockImplementation(async () =>
      ok({
        pages: [
          {
            id: 'p1',
            path: renamed ? 'renamed.md' : 'old.md',
            title: null,
            token_count: 1,
          },
          { id: 'p9', path: 'index.md', title: null, token_count: 1 },
        ],
      }),
    );
    service.getWikiPage.mockImplementation(
      async (_id: string, path: string) => {
        if (path === 'old.md') {
          return renamed
            ? { ok: false, status: 404, json: async () => ({}) }
            : ok({
                page: { id: 'p1', path, content: 'v2 text', version: 2 },
              });
        }
        if (path === 'renamed.md') {
          return ok({
            page: { id: 'p1', path, content: 'v3 text', version: 3 },
          });
        }
        return ok({ page: { id: 'p9', path, content: 'home', version: 1 } });
      },
    );
    service.updateWikiPage.mockResolvedValue({
      ok: false,
      status: 409,
      json: async () => ({}),
    });
    await render(true, 'old.md');
    await openEditor();
    await typeDraft('My edit');
    // Another editor renames the page while this one edits it.
    renamed = true;
    await save();

    // A change, not a deletion: the page now, at its new path, draft kept.
    const alert = sheet()!.querySelector('[data-slot="alert"]');
    expect(alert?.textContent).toContain('settings.sources.wiki.conflict');
    expect(alert?.textContent).not.toContain('settings.sources.wiki.deleted');
    expect(editor()?.value).toBe('My edit');
    expect(container.textContent).toContain('renamed.md');

    service.updateWikiPage.mockResolvedValue(
      ok({ page: { id: 'p1', path: 'renamed.md', version: 4 } }),
    );
    await save();
    expect(service.updateWikiPage.mock.calls[1][1]).toMatchObject({
      path: 'renamed.md',
      expected_version: 3,
    });
    expect(sheet()).toBeNull();
  });

  it('reloads a page recreated after it was deleted, rather than overwriting it', async () => {
    service.updateWikiPage.mockResolvedValue({
      ok: false,
      status: 409,
      json: async () => ({}),
    });
    await render(true);
    await openEditor();
    const gone = {
      ok: false,
      status: 404,
      json: async () => ({ success: false, message: 'Page not found' }),
    };
    // The save's check, then the page read again: gone both times.
    service.getWikiPage.mockResolvedValueOnce(gone).mockResolvedValueOnce(gone);
    await typeDraft('My edit');
    await save();
    // Someone recreated the page meanwhile: the create-only save conflicts.
    service.getWikiPage.mockResolvedValueOnce(
      ok({
        page: {
          path: 'company/meeting-types.md',
          content: 'Their page',
          version: 1,
        },
      }),
    );
    await save();
    expect(service.updateWikiPage.mock.calls[1][1].expected_version).toBe(0);
    const alert = sheet()!.querySelector('[data-slot="alert"]');
    expect(alert?.textContent).toContain('settings.sources.wiki.conflict');
    expect(editor()?.value).toBe('My edit');

    service.updateWikiPage.mockResolvedValue(
      ok({ page: { path: 'company/meeting-types.md', version: 2 } }),
    );
    await save();
    // The next save is checked against the page that is there now.
    expect(service.updateWikiPage.mock.calls[2][1].expected_version).toBe(1);
  });

  it('shows a destructive Alert in the drawer when the save is forbidden', async () => {
    service.updateWikiPage.mockResolvedValue({
      ok: false,
      status: 403,
      json: async () => ({}),
    });
    await render(true);
    await openEditor();
    await typeDraft('My edit');
    await save();
    expect(sheet()).not.toBeNull();
    const alert = sheet()!.querySelector('[data-slot="alert"]');
    expect(alert?.getAttribute('data-variant')).toBe('destructive');
    expect(alert?.textContent).toContain('settings.sources.wiki.forbidden');
    expect(editor()?.value).toBe('My edit');
  });

  it('says the page is too large, and keeps the draft, when the save is over the size cap', async () => {
    service.updateWikiPage.mockResolvedValue({
      ok: false,
      status: 413,
      json: async () => ({ success: false, message: 'Page too large' }),
    });
    await render(true);
    await openEditor();
    await typeDraft('My edit');
    await save();
    expect(sheet()).not.toBeNull();
    const alert = sheet()!.querySelector('[data-slot="alert"]');
    expect(alert?.getAttribute('data-variant')).toBe('destructive');
    expect(alert?.textContent).toContain('settings.sources.wiki.tooLarge');
    expect(editor()?.value).toBe('My edit');
  });

  // PATTERNS.md › Source views: the navigator shows only when there is more
  // than one thing to open; a one-page wiki reads full width, like a
  // one-file source.
  it('hides the navigator for a one-page wiki and opens that page', async () => {
    service.getWikiPages.mockResolvedValue(
      ok({ pages: [{ path: 'index.md', title: null, token_count: 5 }] }),
    );
    await render();
    expect(
      container.querySelector(
        'nav[aria-label="settings.sources.wiki.pagesTitle"]',
      ),
    ).toBeNull();
    expect(service.getWikiPage).toHaveBeenCalledWith('doc', 'index.md', null);
    expect(container.textContent).toContain('index.md');
    expect(container.textContent).toContain('Body text');
  });

  it('shows the empty state when the wiki has no pages', async () => {
    service.getWikiPages.mockResolvedValue(ok({ pages: [] }));
    await render();
    expect(container.textContent).toContain('settings.sources.wiki.empty');
    expect(
      container.querySelector(
        'nav[aria-label="settings.sources.wiki.pagesTitle"]',
      ),
    ).toBeNull();
  });

  it('offers Retry when the pages fail to load', async () => {
    service.getWikiPages.mockResolvedValueOnce({
      ok: false,
      status: 500,
      json: async () => ({}),
    });
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    await render();
    expect(container.textContent).toContain('settings.sources.wiki.loadFailed');
    await act(async () => buttonByText('retry')!.click());
    expect(service.getWikiPages).toHaveBeenCalledTimes(2);
    expect(
      container.querySelector(
        'nav[aria-label="settings.sources.wiki.pagesTitle"]',
      ),
    ).not.toBeNull();
    spy.mockRestore();
  });

  it("shows an agent's name with / and & as written in the stamp", async () => {
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      ok({
        page: {
          path,
          content: 'Body text',
          version: 2,
          updated_via: 'agent',
          updated_agent: { id: 'a1', name: 'Support / Bot & Co' },
        },
      }),
    );
    await render();
    expect(container.textContent).toContain('Edited by Support / Bot & Co');
  });

  it("shows a page's index status in its stamp", async () => {
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      ok({
        page: {
          path,
          content: 'Body text',
          version: 2,
          embed_status: 'pending',
        },
      }),
    );
    await render();
    expect(container.textContent).toContain(
      'settings.sources.wiki.stamp.indexing',
    );
  });

  describe('while the page is indexing', () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    const tick = async (ms: number) => {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });
    };

    const pageAt = (status: string, content = 'Body text') =>
      ok({
        page: {
          path: 'company/meeting-types.md',
          content,
          version: 2,
          embed_status: status,
        },
      });

    it('clears the indexing stamp once the page is embedded', async () => {
      service.getWikiPage
        .mockResolvedValueOnce(pageAt('pending'))
        .mockResolvedValueOnce(pageAt('pending'))
        .mockResolvedValue(pageAt('embedded'));
      await render();
      expect(container.textContent).toContain(
        'settings.sources.wiki.stamp.indexing',
      );
      await tick(3000);
      expect(container.textContent).toContain(
        'settings.sources.wiki.stamp.indexing',
      );
      await tick(3000);
      expect(container.textContent).not.toContain(
        'settings.sources.wiki.stamp.indexing',
      );
      const calls = service.getWikiPage.mock.calls.length;
      await tick(30000);
      expect(service.getWikiPage.mock.calls.length).toBe(calls);
    });

    it('refreshes the status after a save without touching the open editor', async () => {
      service.getWikiPage
        .mockResolvedValueOnce(pageAt('embedded'))
        .mockResolvedValue(pageAt('embedded', 'Somebody else'));
      service.updateWikiPage.mockResolvedValue(
        pageAt('pending', '# Hello\n\nNew body'),
      );
      await render(true);
      await openEditor();
      await typeDraft('# Hello\n\nNew body');
      await save();
      expect(container.textContent).toContain(
        'settings.sources.wiki.stamp.indexing',
      );
      await openEditor();
      await typeDraft('Half-written');
      await tick(3000);
      expect(container.textContent).not.toContain(
        'settings.sources.wiki.stamp.indexing',
      );
      // Only the status merged: the text shown and the draft stay.
      expect(container.textContent).toContain('New body');
      expect(container.textContent).not.toContain('Somebody else');
      expect(editor()?.value).toBe('Half-written');
    });

    // A GET with a signal is never shared by the API client, so a reload of
    // the page after a restore can't be answered by a poll sent before it.
    it('sends each status poll with its own signal and aborts it when polling stops', async () => {
      let pollSignal: AbortSignal | undefined;
      service.getWikiPage
        .mockResolvedValueOnce(pageAt('pending'))
        .mockImplementation(
          (
            _id: string,
            _path: string,
            _token: unknown,
            signal?: AbortSignal,
          ) => {
            pollSignal = signal;
            return new Promise(() => {});
          },
        );
      await render();
      await tick(3000);
      expect(pollSignal).toBeInstanceOf(AbortSignal);
      expect(pollSignal!.aborted).toBe(false);
      await act(async () => root.unmount());
      root = createRoot(container);
      expect(pollSignal!.aborted).toBe(true);
    });

    it('stops polling when the page is closed', async () => {
      service.getWikiPage.mockResolvedValue(pageAt('pending'));
      await render();
      const calls = service.getWikiPage.mock.calls.length;
      await act(async () => root.unmount());
      root = createRoot(container);
      await tick(30000);
      expect(service.getWikiPage.mock.calls.length).toBe(calls);
    });
  });

  // Bug: a failed page switch kept the previous page's "Edited by · vN".
  it("drops the previous page's stamp when the next page fails to load", async () => {
    service.getWikiPage.mockImplementation(async (_id: string, path: string) =>
      path === 'index.md'
        ? { ok: false, status: 500, json: async () => ({}) }
        : ok({ page: { path, content: 'Body text', version: 3 } }),
    );
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    await render();
    expect(container.textContent).toContain('Edited by');
    const home = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="command-item"]'),
    ).find((el) => el.textContent?.includes('settings.sources.wiki.home'))!;
    await act(async () => home.click());
    expect(container.textContent).toContain(
      'settings.sources.wiki.pageLoadFailed',
    );
    expect(container.textContent).not.toContain('Edited by');
    expect(container.textContent).not.toContain('Body text');
    spy.mockRestore();
  });
});
