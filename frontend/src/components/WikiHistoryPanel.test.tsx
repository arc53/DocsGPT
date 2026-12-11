import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      const short = key.replace('settings.sources.wiki.', '');
      if (!opts) return short;
      const values = Object.entries(opts)
        .filter(([name]) => name !== 'interpolation')
        .map(([name, value]) => `${name}=${String(value)}`)
        .join(',');
      return `${short}(${values})`;
    },
  }),
  Trans: ({ i18nKey }: { i18nKey: string }) => i18nKey,
}));

vi.mock('react-redux', () => ({
  useSelector: () => 'tok',
  useDispatch: () => vi.fn(),
}));

vi.mock('../hooks', () => ({
  useDarkTheme: () => [false],
  useDebouncedValue: (value: unknown) => value,
  useLoaderState: (initial: boolean) => useState(initial),
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
  useOutsideAlerter: () => undefined,
}));

vi.mock('../api/services/userService', () => ({
  default: {
    getWikiRevisions: vi.fn(),
    getWikiRevision: vi.fn(),
    restoreWikiRevision: vi.fn(),
    getDeletedWikiPages: vi.fn(),
  },
}));

import userService from '../api/services/userService';
import { TooltipProvider } from './ui/tooltip';
import WikiHistoryPanel from './WikiHistoryPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const service = userService as unknown as Record<
  | 'getWikiRevisions'
  | 'getWikiRevision'
  | 'restoreWikiRevision'
  | 'getDeletedWikiPages',
  ReturnType<typeof vi.fn>
>;

const respond = (status: number, body: unknown = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

const PAGE = {
  id: 'p1',
  path: '/carriers/baltic-star.md',
  title: 'Baltic Star',
  version: 3,
};

const REVISIONS = [
  {
    id: 'r3',
    page_id: 'p1',
    path: PAGE.path,
    version: 3,
    action: 'edit',
    channel: 'agent',
    actor: 'me',
    agent: { id: 'a1', name: 'Policy Assistant' },
    conversation_id: 'c1',
    created_at: '2026-12-04T15:40:00Z',
  },
  {
    id: 'r2',
    page_id: 'p1',
    path: PAGE.path,
    version: 2,
    action: 'edit',
    channel: 'human',
    actor: 'u2',
    actor_name: 'lena@example.com',
    created_at: '2026-12-02T11:05:00Z',
  },
  {
    id: 'r1',
    page_id: 'p1',
    path: PAGE.path,
    version: 1,
    action: 'edit',
    created_at: '2026-11-12T10:02:00Z',
  },
];

describe('WikiHistoryPanel', () => {
  let container: HTMLDivElement;
  let root: Root;
  const onRestored = vi.fn();
  const onOpenChange = vi.fn();

  beforeEach(() => {
    Object.values(service).forEach((fn) => fn.mockReset());
    onRestored.mockReset();
    onOpenChange.mockReset();
    service.getWikiRevisions.mockResolvedValue(
      respond(200, { revisions: REVISIONS }),
    );
    service.getWikiRevision.mockImplementation(async (_doc, id: string) =>
      respond(200, {
        revision: {
          ...REVISIONS.find((r) => r.id === id),
          content: id === 'r3' ? 'Transit 38-hour.\n' : 'Transit 40-hour.\n',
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
    document.body.innerHTML = '';
  });

  const render = async (
    props: Partial<React.ComponentProps<typeof WikiHistoryPanel>> = {},
  ) => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <TooltipProvider>
            <WikiHistoryPanel
              open
              onOpenChange={onOpenChange}
              mode="page"
              docId="doc"
              canEdit
              readerId="me"
              page={PAGE}
              content={'Transit 38-hour.\n'}
              homeLabel="Home"
              onRestored={onRestored}
              {...props}
            />
          </TooltipProvider>
        </MemoryRouter>,
      );
    });
  };

  const rows = () =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        '[data-slot="list-row"] button',
      ),
    );

  const buttonByText = (text: string) =>
    Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === text,
    );

  const click = async (element: Element | undefined | null) => {
    expect(element).toBeTruthy();
    await act(async () => {
      (element as HTMLElement).click();
    });
  };

  it('lists the page history by page id, labelled by channel, never "unknown"', async () => {
    await render();
    expect(service.getWikiRevisions).toHaveBeenCalledWith(
      'doc',
      { pageId: 'p1' },
      'tok',
    );
    const text = rows().map((row) => row.textContent);
    expect(text[0]).toContain('stamp.editedBy(who=Policy Assistant)');
    expect(text[0]).toContain('history.current');
    expect(text[1]).toContain('stamp.editedBy(who=lena@example.com)');
    expect(text[1]).not.toContain('history.current');
    expect(text[2]).toContain('history.action.edited');
    expect(document.body.textContent).not.toContain('unknown');
    expect(document.body.textContent).toContain('history.kept');
  });

  it('shows an older version against the page now and restores it after a confirm', async () => {
    service.restoreWikiRevision.mockResolvedValue(
      respond(200, { page: { ...PAGE, version: 4 } }),
    );
    await render();
    await click(rows()[1]);
    expect(service.getWikiRevision).toHaveBeenCalledWith('doc', 'r2', 'tok');
    const diff = document.body.querySelector(
      '[data-testid="wiki-version-diff"]',
    );
    expect(diff?.querySelector('del')?.textContent).toContain('40-hour');
    expect(diff?.querySelector('ins')?.textContent).toContain('38-hour');
    expect(document.body.textContent).toContain(
      'history.versionTitle(version=2)',
    );

    await click(buttonByText('history.restore'));
    expect(document.body.textContent).toContain(
      'history.confirmTitle(version=2,title=Baltic Star)',
    );
    await click(buttonByText('history.confirmSubmit'));
    expect(service.restoreWikiRevision).toHaveBeenCalledWith(
      'doc',
      'r2',
      { expected_version: 3 },
      'tok',
    );
    expect(onRestored).toHaveBeenCalledWith({ ...PAGE, version: 4 });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('keeps a stale restore in the confirm with the conflict line', async () => {
    service.restoreWikiRevision.mockResolvedValue(respond(409));
    await render();
    await click(rows()[1]);
    await click(buttonByText('history.restore'));
    await click(buttonByText('history.confirmSubmit'));
    expect(document.body.textContent).toContain('history.conflict');
    expect(onRestored).not.toHaveBeenCalled();
  });

  it('offers no restore to a viewer, nor for the current version', async () => {
    await render({ canEdit: false });
    await click(rows()[1]);
    expect(buttonByText('history.restore')).toBeUndefined();

    await render();
    await click(
      document.body.querySelector('button[aria-label="sidePanel.back"]'),
    );
    await click(rows()[0]);
    expect(document.body.textContent).toContain('history.noChanges');
    expect(buttonByText('history.restore')).toBeUndefined();
  });

  it('offers to restore a version whose text matches but whose title differs, and says so', async () => {
    service.getWikiRevision.mockResolvedValue(
      respond(200, {
        revision: { ...REVISIONS[1], content: 'Transit 38-hour.\n' },
      }),
    );
    service.getWikiRevisions.mockResolvedValue(
      respond(200, {
        revisions: [
          REVISIONS[0],
          { ...REVISIONS[1], title: 'Baltic Star Line' },
          REVISIONS[2],
        ],
      }),
    );
    await render();
    await click(rows()[1]);
    expect(document.body.textContent).not.toContain('history.noChanges');
    expect(document.body.textContent).toContain(
      'history.titleChange(title=Baltic Star Line,current=Baltic Star)',
    );
    expect(document.body.textContent).toContain('history.sameText');
    expect(buttonByText('history.restore')).toBeTruthy();
  });

  it('says a version too different to compare line by line is shown whole, and still restores it', async () => {
    const lines = (word: string) =>
      Array.from({ length: 3000 }, (_, i) => `${word} ${i}\n`).join('');
    service.getWikiRevision.mockResolvedValue(
      respond(200, { revision: { ...REVISIONS[1], content: lines('old') } }),
    );
    await render({ content: lines('new') });
    await click(rows()[1]);
    expect(document.body.textContent).toContain('history.tooDifferent');
    expect(
      document.body.querySelector('[data-testid="wiki-version-diff"]'),
    ).toBeNull();
    expect(
      document.body.querySelector('[data-testid="wiki-version-text"]')
        ?.textContent,
    ).toBe(lines('old'));
    expect(document.body.textContent).not.toContain('history.changesSince');
    expect(buttonByText('history.restore')).toBeTruthy();
  });

  it('links the reader to the chat their agent edited in', async () => {
    await render();
    await click(rows()[0]);
    const link = Array.from(document.body.querySelectorAll('a')).find(
      (a) => a.textContent === 'history.openChat',
    );
    expect(link?.getAttribute('href')).toBe('/c/c1');
  });

  it('loads older deleted pages as the list end scrolls into view', async () => {
    let reach!: () => void;
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(cb: IntersectionObserverCallback) {
          reach = () =>
            cb(
              [{ isIntersecting: true } as IntersectionObserverEntry],
              this as unknown as IntersectionObserver,
            );
        }
        observe() {}
        disconnect() {}
      },
    );
    const tombstone = (n: number) => ({
      id: `t${n}`,
      page_id: `p${n}`,
      path: `/old/${n}.md`,
      title: `Old ${n}`,
      version: 2,
      action: 'delete',
    });
    service.getDeletedWikiPages
      .mockResolvedValueOnce(
        respond(200, {
          pages: Array.from({ length: 50 }, (_, n) => tombstone(n)),
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        respond(200, {
          pages: [tombstone(49), tombstone(50)],
          has_more: false,
        }),
      );
    try {
      await render({ mode: 'deleted', page: null, content: '' });
      expect(rows()).toHaveLength(50);
      await act(async () => reach());
      expect(service.getDeletedWikiPages).toHaveBeenLastCalledWith(
        'doc',
        { limit: 50, after: 't49' },
        'tok',
      );
      expect(rows()).toHaveLength(51);
      expect(rows()[50].textContent).toContain('Old 50');
      expect(document.body.textContent).toContain('pagination.noOlder');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  const tombstones = (from: number, count: number) =>
    Array.from({ length: count }, (_, i) => ({
      id: `t${from + i}`,
      page_id: `p${from + i}`,
      path: `/old/${from + i}.md`,
      title: `Old ${from + i}`,
      version: 2,
      action: 'delete',
    }));

  const deletedNotice = (key: string) =>
    Array.from(document.body.querySelectorAll('[data-slot="alert"]')).find(
      (el) => el.textContent?.includes(key),
    );

  it('reads the deleted pages again from the start when the next page is refused, and says why above the list', async () => {
    let reach!: () => void;
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(cb: IntersectionObserverCallback) {
          reach = () =>
            cb(
              [{ isIntersecting: true } as IntersectionObserverEntry],
              this as unknown as IntersectionObserver,
            );
        }
        observe() {}
        disconnect() {}
      },
    );
    service.getDeletedWikiPages
      .mockResolvedValueOnce(
        respond(200, { pages: tombstones(0, 50), has_more: true }),
      )
      // The cursor's tombstone was pruned meanwhile.
      .mockResolvedValueOnce(respond(409, { success: false }))
      .mockResolvedValueOnce(
        respond(200, { pages: tombstones(100, 2), has_more: false }),
      );
    try {
      await render({ mode: 'deleted', page: null, content: '' });
      await act(async () => reach());
      expect(service.getDeletedWikiPages.mock.calls.map((c) => c[1])).toEqual([
        { limit: 50 },
        { limit: 50, after: 't49' },
        { limit: 50 },
      ]);
      expect(rows().map((row) => row.textContent)).toEqual([
        expect.stringContaining('Old 100'),
        expect.stringContaining('Old 101'),
      ]);
      expect(deletedNotice('history.deletedListChangedNotice')).toBeDefined();
      expect(document.body.textContent).not.toContain('pagination.olderFailed');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('stops reading the deleted pages again when the next page is refused twice in a row', async () => {
    // A sentinel always in view: each list end asks for the next page at once.
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(private cb: IntersectionObserverCallback) {}
        observe() {
          this.cb(
            [{ isIntersecting: true } as IntersectionObserverEntry],
            this as unknown as IntersectionObserver,
          );
        }
        disconnect() {}
      },
    );
    service.getDeletedWikiPages.mockImplementation(
      async (_doc: string, page: { after?: string }) =>
        page.after
          ? respond(409, { success: false })
          : respond(200, { pages: tombstones(0, 50), has_more: true }),
    );
    try {
      await render({ mode: 'deleted', page: null, content: '' });
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(service.getDeletedWikiPages).toHaveBeenCalledTimes(4);
      expect(document.body.textContent).toContain('pagination.olderFailed');
      expect(deletedNotice('history.deletedListChangedNotice')).toBeDefined();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('says why the deleted pages were read again only once they are, not beside a failed read', async () => {
    let reach!: () => void;
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(cb: IntersectionObserverCallback) {
          reach = () =>
            cb(
              [{ isIntersecting: true } as IntersectionObserverEntry],
              this as unknown as IntersectionObserver,
            );
        }
        observe() {}
        disconnect() {}
      },
    );
    let answerReload!: () => void;
    const reloaded = new Promise<void>((resolve) => (answerReload = resolve));
    service.getDeletedWikiPages
      .mockResolvedValueOnce(
        respond(200, { pages: tombstones(0, 50), has_more: true }),
      )
      .mockResolvedValueOnce(respond(409, { success: false }))
      .mockImplementationOnce(async () => {
        await reloaded;
        return respond(500);
      });
    try {
      await render({ mode: 'deleted', page: null, content: '' });
      await act(async () => reach());
      // Read again from the start, not yet back.
      expect(
        document.body.querySelector('[data-testid="wiki-history-loading"]'),
      ).not.toBeNull();
      expect(deletedNotice('history.deletedListChangedNotice')).toBeUndefined();

      // The read from the start failed: the error alone, with Retry.
      await act(async () => answerReload());
      expect(document.body.textContent).toContain('history.loadFailed');
      expect(buttonByText('retry')).toBeTruthy();
      expect(deletedNotice('history.deletedListChangedNotice')).toBeUndefined();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('drops a next page refused after the panel closed, and reopens on the list with nothing selected', async () => {
    let reach!: () => void;
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(cb: IntersectionObserverCallback) {
          reach = () =>
            cb(
              [{ isIntersecting: true } as IntersectionObserverEntry],
              this as unknown as IntersectionObserver,
            );
        }
        observe() {}
        disconnect() {}
      },
    );
    let refuse!: () => void;
    const refused = new Promise<void>((resolve) => (refuse = resolve));
    let nextPages = 0;
    service.getDeletedWikiPages.mockImplementation(
      async (_doc: string, page: { after?: string }) => {
        if (!page.after) {
          return respond(200, { pages: tombstones(0, 50), has_more: true });
        }
        nextPages += 1;
        // The first next page is refused only once the panel has closed.
        if (nextPages === 1) await refused;
        return respond(409, { success: false });
      },
    );
    service.getWikiRevision.mockImplementation(async (_doc, id: string) =>
      respond(200, { revision: { id, content: 'Last words' } }),
    );
    const deleted = { mode: 'deleted', page: null, content: '' } as const;
    try {
      await render(deleted);
      await act(async () => reach());
      await click(rows()[3]);
      expect(document.body.textContent).toContain('history.lastText');

      await render({ ...deleted, open: false });
      await act(async () => {
        refuse();
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      await render(deleted);

      expect(document.body.textContent).not.toContain('history.lastText');
      expect(rows()).toHaveLength(50);
      expect(
        rows().some((row) => row.getAttribute('aria-current') === 'true'),
      ).toBe(false);
      expect(deletedNotice('history.deletedListChangedNotice')).toBeUndefined();

      // A next page refused now reads the list again, as the first one would.
      await act(async () => reach());
      expect(service.getDeletedWikiPages.mock.calls.map((c) => c[1])).toEqual([
        { limit: 50 },
        { limit: 50, after: 't49' },
        { limit: 50 },
        { limit: 50, after: 't49' },
        { limit: 50 },
      ]);
      expect(deletedNotice('history.deletedListChangedNotice')).toBeDefined();
      expect(document.body.textContent).not.toContain('pagination.olderFailed');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('lists deleted pages and restores one only while it is still deleted', async () => {
    service.getDeletedWikiPages.mockResolvedValue(
      respond(200, {
        pages: [
          {
            id: 't1',
            page_id: 'p9',
            path: '/old/notes.md',
            title: 'Old notes',
            version: 5,
            action: 'delete',
            channel: 'human',
            actor: 'me',
            created_at: '2026-12-01T09:00:00Z',
          },
        ],
      }),
    );
    service.getWikiRevision.mockResolvedValue(
      respond(200, { revision: { id: 't1', content: 'Last words' } }),
    );
    service.restoreWikiRevision.mockResolvedValue(
      respond(200, { page: { path: '/old/notes.md' } }),
    );
    await render({ mode: 'deleted', page: null, content: '' });
    expect(service.getWikiRevisions).not.toHaveBeenCalled();
    expect(service.getDeletedWikiPages).toHaveBeenCalledWith(
      'doc',
      { limit: 50 },
      'tok',
    );
    expect(
      document.body.querySelector('[data-slot="load-more-status"]'),
    ).toBeNull();
    const row = rows()[0];
    expect(row.textContent).toContain('Old notes');
    expect(row.textContent).toContain(
      'history.action.deletedBy(who=stamp.you)',
    );
    await click(row);
    expect(document.body.textContent).toContain('Last words');
    await click(buttonByText('history.restore'));
    await click(buttonByText('history.confirmSubmit'));
    expect(service.restoreWikiRevision).toHaveBeenCalledWith(
      'doc',
      't1',
      { expected_version: 0 },
      'tok',
    );
    expect(onRestored).toHaveBeenCalledWith({ path: '/old/notes.md' });
  });
  it('reads the deleted pages again when a restore is refused, and says why above the list', async () => {
    const notes = {
      id: 't1',
      page_id: 'p9',
      path: '/old/notes.md',
      title: 'Old notes',
      version: 5,
      action: 'delete',
    };
    service.getDeletedWikiPages
      .mockResolvedValueOnce(respond(200, { pages: [notes] }))
      .mockResolvedValueOnce(respond(200, { pages: [] }));
    service.getWikiRevision.mockResolvedValue(
      respond(200, { revision: { id: 't1', content: 'Last words' } }),
    );
    service.restoreWikiRevision.mockResolvedValue(respond(409));
    await render({ mode: 'deleted', page: null, content: '' });
    await click(rows()[0]);
    await click(buttonByText('history.restore'));
    await click(buttonByText('history.confirmSubmit'));
    // The confirm closes, the list is read again, and the notice explains.
    expect(buttonByText('history.confirmSubmit')).toBeUndefined();
    expect(service.getDeletedWikiPages).toHaveBeenCalledTimes(2);
    expect(rows()).toHaveLength(0);
    const notice = Array.from(
      document.body.querySelectorAll('[data-slot="alert"]'),
    ).find((el) => el.textContent?.includes('history.deletedConflictNotice'));
    expect(notice).toBeDefined();
    expect(document.body.textContent).toContain('history.deletedEmpty');
    expect(onRestored).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });
});
