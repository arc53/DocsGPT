import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';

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

import userService from '../../api/services/userService';
import TreeBrowser from './TreeBrowser';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const NESTED = {
  legal: {
    '2024': { 'msa.pdf': { type: 'pdf', size_bytes: 10, token_count: 700 } },
  },
  'readme.md': { type: 'md', size_bytes: 5, token_count: 300 },
};

describe('TreeBrowser: Details of a chunk in Added by hand', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    state.chunks = [];
    state.extra = {};
    vi.mocked(userService.getSourceDocument).mockClear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const openDetails = async (metadata: Record<string, unknown>) => {
    state.structure = NESTED;
    state.extra = {
      manual_chunks: { total: 1, unattached: 1, unattached_tokens: 5 },
    };
    state.chunks = [{ doc_id: 'm1', text: 'note', metadata }];
    await act(async () => {
      root.render(
        <TreeBrowser
          docId="doc"
          sourceName="Contracts"
          onBackToDocuments={() => {}}
          topRightAction={null}
        />,
      );
    });
    // Added by hand is the navigator's last item.
    const items = Array.from(
      container.querySelectorAll('[data-slot="command-item"]'),
    );
    await act(async () => (items.at(-1) as HTMLElement).click());
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('button[data-slot="card"]')!
        .click(),
    );
    const toggle = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('button'),
    ).find(
      (el) =>
        el.textContent?.trim() === 'settings.sources.chunkDetails.details',
    )!;
    await act(async () => toggle.click());
    return document.querySelector<HTMLElement>('[data-testid="chunk-details"]');
  };

  const documentRow = (details: HTMLElement | null) =>
    Array.from(details?.querySelectorAll('dt') ?? []).find(
      (dt) => dt.textContent === 'settings.sources.chunkDetails.document',
    )?.nextElementSibling ?? null;

  it('names no document for a chunk added outside any file, as its tile says No file', async () => {
    const details = await openDetails({
      chunk_origin: 'manual',
      source: 'Contracts',
      title: 'Pickup note',
    });
    expect(details?.textContent).toContain('Pickup note');
    expect(details?.textContent).not.toContain('Contracts');
    expect(documentRow(details)).toBeNull();
  });

  it('names the deleted file it was added to as plain text, with no Details to open', async () => {
    const details = await openDetails({
      chunk_origin: 'manual',
      source: 'gone.md',
      path: 'gone.md',
    });
    const row = documentRow(details);
    expect(row?.textContent).toBe('gone.md');
    expect(row?.querySelector('button')).toBeNull();
    expect(userService.getSourceDocument).not.toHaveBeenCalled();
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  });
});
