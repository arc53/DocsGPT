import { act, useLayoutEffect } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const { reply } = vi.hoisted(() => ({
  reply: { body: {} as Record<string, unknown>, ok: true },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts ? `${key} ${JSON.stringify(opts)}` : key,
  }),
}));

vi.mock('react-redux', () => ({
  useSelector: () => 'tok',
  useDispatch: () => vi.fn(),
}));

vi.mock('../../hooks', () => ({
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));

vi.mock('../../api/services/userService', () => ({
  default: {
    getSourceDocument: vi.fn(async () => ({
      ok: reply.ok,
      json: async () => reply.body,
    })),
  },
}));

import userService from '../../api/services/userService';
import DocumentDetailsPanel from './DocumentDetailsPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const KEY = 'settings.sources.documentDetails';
const FONTS =
  '1 composite (Type0) font(s) carry no ToUnicode map; extracted text may silently omit glyphs';

describe('DocumentDetailsPanel', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    reply.ok = true;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (
    props: Partial<React.ComponentProps<typeof DocumentDetailsPanel>> = {},
  ) => {
    await act(async () => {
      root.render(
        <DocumentDetailsPanel
          open
          onOpenChange={vi.fn()}
          sourceId="src"
          path="Contracts/msa.pdf"
          name="msa.pdf"
          {...props}
        />,
      );
    });
  };

  const panel = () => document.querySelector('[role="dialog"]') as HTMLElement;
  const labels = () =>
    Array.from(panel().querySelectorAll('dt')).map((dt) => dt.textContent);
  const headings = () =>
    Array.from(panel().querySelectorAll('h3')).map((h) => h.textContent);

  it('renders a legacy document with every field missing', async () => {
    reply.body = { success: true, document: null, fetch_failure: null };
    await render({ node: undefined, chunks: null });

    expect(userService.getSourceDocument).toHaveBeenLastCalledWith(
      'src',
      'Contracts/msa.pdf',
      'tok',
      undefined,
    );
    // Titled by the tree's name, with the tree path under it.
    expect(panel().textContent).toContain('msa.pdf');
    expect(panel().textContent).toContain('Contracts/msa.pdf');
    expect(panel().textContent).toContain(`${KEY}.legacy`);
    // Nothing to show: no rows, no sections, no alert, no link.
    expect(labels()).toEqual([]);
    expect(headings()).toEqual([]);
    expect(panel().querySelector('[role="alert"]')).toBeNull();
    expect(panel().querySelector('a')).toBeNull();
  });

  it('says the details are unavailable when their lookup failed, not that the file is legacy', async () => {
    reply.body = {
      success: true,
      document: null,
      unavailable: true,
      fetch_failure: null,
    };
    await render({ node: { type: 'pdf', token_count: 3 } });
    expect(panel().textContent).toContain(`${KEY}.unavailable`);
    expect(panel().textContent).not.toContain(`${KEY}.legacy`);
    expect(labels()).toContain('settings.sources.tokens');
  });

  it('a legacy document still shows what the tree knows', async () => {
    reply.body = { success: true, document: null, fetch_failure: null };
    await render({
      node: { type: 'application/pdf', size_bytes: 2048, token_count: 3640 },
      chunks: 5,
    });
    expect(headings()).toEqual([`${KEY}.document`, `${KEY}.inDocsgpt`]);
    expect(labels()).toEqual([
      'settings.sources.type',
      'settings.sources.size',
      'settings.sources.chunks',
      'settings.sources.tokens',
    ]);
    expect(panel().textContent).toContain('PDF');
  });

  it('replaces a generic partial-read message with language repair instructions', async () => {
    reply.body = {
      success: true,
      document: {
        filename: 'msa.pdf',
        path: 'Contracts/msa.pdf',
        parse: {
          partial: true,
          ocr: { language_warning: { unavailable: ['chi_sim'] } },
        },
      },
    };
    await render({ node: undefined, chunks: null });
    const message = panel().querySelector('[role="alert"]')?.textContent;
    expect(message).toContain('Contracts/msa.pdf');
    expect(message).toContain('chi_sim');
    expect(message).toContain('ocrLanguageWarning.retrySource');
    expect(message).not.toContain(`${KEY}.partial`);
  });

  it('shows every section of a synced document, its warnings by code', async () => {
    reply.body = {
      success: true,
      document: {
        title: 'Master Services Agreement',
        filename: 'msa.pdf',
        path: 'Contracts/msa.pdf',
        url: 'https://drive.google.com/file/d/1Qe7/view',
        media_type: 'application/pdf',
        version: '2026-11-14T16:02:00.000Z',
        origin_created_at: '2026-02-03T09:14:00+00:00',
        origin_modified_at: '2026-11-14T16:02:00+00:00',
        author: 'Lena Fischer',
        fetched_at: '2026-12-06T06:00:00+00:00',
        indexed_at: '2026-11-14T18:05:00+00:00',
        parse: {
          engine: 'anydoc',
          engine_version: '0.2.4',
          pages: 18,
          duration_ms: 4200,
          ocr: { pages: 2 },
          warnings: [
            { code: 'pdf_fonts_without_tounicode', count: 1, message: FONTS },
            { code: null, message: 'Something new' },
          ],
        },
      },
      fetch_failure: null,
    };
    await render({
      node: { type: 'application/pdf', size_bytes: 2048, token_count: 9812 },
      chunks: 22,
      provider: 'google_drive',
    });
    expect(panel().querySelector('h2')?.textContent).toBe(
      'Master Services Agreement',
    );
    expect(headings()).toEqual([
      `${KEY}.document`,
      `${KEY}.originIn {"provider":"Google Drive","interpolation":{"escapeValue":false}}`,
      `${KEY}.inDocsgpt`,
      `${KEY}.parsing`,
    ]);
    // Drive's version is its modified time: not shown twice. Its author is the owner.
    expect(labels()).toEqual([
      `${KEY}.fileName`,
      `${KEY}.link`,
      'settings.sources.type',
      'settings.sources.size',
      `${KEY}.owner`,
      `${KEY}.created`,
      `${KEY}.modified`,
      `${KEY}.indexed`,
      `${KEY}.lastFetched`,
      'settings.sources.chunks',
      'settings.sources.tokens',
      `${KEY}.parser`,
      `${KEY}.pages`,
      `${KEY}.ocr`,
      `${KEY}.parseTime`,
    ]);
    const alert = panel().querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain(`${KEY}.withWarnings`);
    expect(alert.textContent).toContain(
      `${KEY}.warnings.fontsWithoutUnicode {"count":1}`,
    );
    // A code this build doesn't know shows its stored text.
    expect(alert.textContent).toContain('Something new');
    expect(alert.textContent).not.toContain(FONTS);
    const open = panel().querySelector<HTMLAnchorElement>(
      `a[aria-label^="${KEY}.openIn"]`,
    );
    expect(open?.href).toBe('https://drive.google.com/file/d/1Qe7/view');
  });

  it.each([
    [6, true, 'warning', 'settings.sources.fetchFailing', 'alert'],
    [2, false, 'info', 'settings.sources.fetchRetrying', 'note'],
  ])(
    '%i failed fetches show a %s… badge and alert',
    async (failures, stale, variant, word, role) => {
      reply.body = {
        success: true,
        document: { indexed_at: '2026-11-14T18:05:00+00:00' },
        fetch_failure: {
          failures,
          stale,
          error: '403 Forbidden',
          since: '2026-11-28T00:00:00+00:00',
        },
      };
      await render();
      const badge = panel().querySelector(
        `[data-slot="badge"][data-variant="${variant}"]`,
      );
      expect(badge?.textContent).toBe(word);
      const alert = panel().querySelector(
        `[data-slot="alert"][data-variant="${variant}"]`,
      )!;
      expect(alert.getAttribute('role')).toBe(role);
      expect(alert.textContent).toContain('403 Forbidden');
    },
  );

  it("asks for the row of the chunk's own document when it was opened from one", async () => {
    reply.body = {
      success: true,
      document: { id: 'd2', title: 'MSA 2025', path: 'Contracts/msa.pdf' },
      shared_path: false,
      fetch_failure: null,
    };
    await render({ docId: 'd2' });
    expect(userService.getSourceDocument).toHaveBeenLastCalledWith(
      'src',
      'Contracts/msa.pdf',
      'tok',
      'd2',
    );
    expect(panel().textContent).not.toContain(`${KEY}.sharedPath`);
  });

  // The panel stays open from one document to the next (the reader moves
  // through the tree), so the last one's facts must not show for a frame.
  it("never shows the previous document's facts while the next one loads", async () => {
    reply.body = {
      success: true,
      document: { id: 'd1', title: 'MSA 2024', path: 'Contracts/msa.pdf' },
      fetch_failure: null,
    };
    await render();
    expect(panel().textContent).toContain('MSA 2024');

    vi.mocked(userService.getSourceDocument).mockReturnValueOnce(
      new Promise(() => undefined),
    );
    // Reads the dialog after each commit, before the effects run.
    const commits: string[] = [];
    function Probe() {
      useLayoutEffect(() => {
        commits.push(panel()?.textContent ?? '');
      });
      return null;
    }
    await act(async () => {
      root.render(
        <>
          <DocumentDetailsPanel
            open
            onOpenChange={vi.fn()}
            sourceId="src"
            path="Contracts/sow.pdf"
            name="sow.pdf"
          />
          <Probe />
        </>,
      );
    });
    expect(commits.length).toBeGreaterThan(0);
    for (const text of commits) expect(text).not.toContain('MSA 2024');
  });

  it('says when several documents share the path and it shows one of them', async () => {
    reply.body = {
      success: true,
      document: { id: 'd1', title: 'MSA 2024', path: 'Contracts/msa.pdf' },
      shared_path: true,
      fetch_failure: null,
    };
    await render();
    expect(panel().textContent).toContain('MSA 2024');
    expect(panel().textContent).toContain(`${KEY}.sharedPath`);
  });

  it('says when the details could not load', async () => {
    reply.ok = false;
    reply.body = { success: false };
    await render({ node: { type: 'pdf', token_count: 3 } });
    expect(panel().textContent).toContain(`${KEY}.loadError`);
    expect(labels()).toContain('settings.sources.tokens');
  });

  it.each([
    ['could not load', false, { success: false }, 'loadError'],
    [
      'were unavailable',
      true,
      { success: true, document: null, unavailable: true },
      'unavailable',
    ],
  ])(
    'offers a retry when the details %s, and shows them once it works',
    async (_case, ok, body, key) => {
      reply.ok = ok;
      reply.body = body;
      await render({ node: { type: 'pdf', token_count: 3 } });
      const failed = panel().querySelector(
        '[data-slot="empty-state"][data-tone="destructive"]',
      )!;
      expect(failed.textContent).toContain(`${KEY}.${key}`);
      // The tree's facts stay under it.
      expect(labels()).toContain('settings.sources.tokens');

      reply.ok = true;
      reply.body = {
        success: true,
        document: { title: 'Master Services Agreement' },
        fetch_failure: null,
      };
      const calls = vi.mocked(userService.getSourceDocument).mock.calls.length;
      const retry = Array.from(failed.querySelectorAll('button')).find(
        (button) => button.textContent === 'retry',
      )!;
      await act(async () => retry.click());
      expect(userService.getSourceDocument).toHaveBeenCalledTimes(calls + 1);
      expect(panel().querySelector('[data-slot="empty-state"]')).toBeNull();
      expect(panel().querySelector('h2')?.textContent).toBe(
        'Master Services Agreement',
      );
    },
  );
});
