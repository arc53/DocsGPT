import { act, useContext, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

import type { Doc } from '../models/misc';
import type { SSEEvent } from '../notifications/notificationsSlice';
import type { SourceSyncPaused } from '../payer/types';

const syncUpdates = vi.hoisted(() => ({
  events: [] as SSEEvent[],
  dispatch: vi.fn(async () => [] as Doc[]),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: Record<string, unknown>) => {
      if (!options) return key;
      const params = Object.entries(options)
        .filter(([name]) => name !== 'interpolation')
        .map(([name, value]) => `${name}=${value}`)
        .join(',');
      return `${key}(${params})`;
    },
    i18n: { language: 'en' },
  }),
}));
vi.mock('react-redux', () => ({
  useDispatch: () => syncUpdates.dispatch,
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({
      preference: { token: null, sourceDocs: [] },
      upload: { tasks: [] },
      graphBuild: {
        builds: {
          'team-1': {
            status: 'building',
            current: 1,
            total: 2,
            nodes: 0,
            edges: 0,
          },
        },
      },
      connectors: {
        connections: [],
        loaded: true,
        startedSyncs: [],
        // The team's Drive, connected by Lena.
        teams: {
          t1: {
            catalog: [],
            connections: [
              ...['editor', 'admin'].map((role) => ({
                id: role,
                connector_key: 'google_drive',
                name: 'Team Drive',
                status: 'reconnect_needed',
                owner: 'team',
                team_id: 't1',
                allowed_actions:
                  role === 'admin' ? ['view', 'manage'] : ['view'],
              })),
              {
                id: 'team-conn',
                connector_key: 'google_drive',
                status: 'paused',
                owner: 'team',
                team_id: 't1',
                connected_by: { user_id: 'lena', label: 'Lena' },
              },
            ],
            loaded: true,
            loading: false,
            failed: false,
            latestRequestId: null,
          },
        },
      },
      notifications: { recentEvents: syncUpdates.events },
      folders: {
        tree: {
          items: [],
          loaded: true,
          loading: false,
          failed: false,
          latestRequestId: null,
          removedParents: {},
        },
      },
      workspace: {
        current: 't1',
        workspaces: [
          { id: 'personal', kind: 'personal', name: 'Personal' },
          { id: 't1', kind: 'team', name: 'Operations', role: 'editor' },
        ],
        loaded: true,
        loading: false,
        epoch: 0,
        lastReason: null,
        latestRequestId: null,
      },
    }),
}));
vi.mock('../hooks', () => ({
  useDebouncedValue: (value: unknown) => value,
  useLoaderState: (initial: boolean) => useState(initial),
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));
vi.mock('../api/services/userService', () => ({
  default: {
    getS3Skipped: vi.fn(async () => ({
      ok: true,
      json: async () => ({
        success: true,
        total: 1,
        retained: 1,
        files: [
          {
            path: 'docs/old.md',
            reason: 'file_too_big',
            retained: true,
            revision: 'v1',
          },
        ],
      }),
    })),
  },
}));
vi.mock('../api/services/modelService', () => ({
  default: { getModels: vi.fn(), transformModels: vi.fn(() => []) },
}));
vi.mock('../preferences/preferenceApi', () => ({
  getDocs: vi.fn(async () => []),
  getDocsWithPagination: vi.fn(),
}));
vi.mock('./SourceConfigModal', () => ({ default: () => null }));
vi.mock('./TestRetrievalModal', () => ({ default: () => null }));
vi.mock('./ConvertToWikiModal', () => ({ default: () => null }));
vi.mock('./EnableGraphRAGModal', () => ({ default: () => null }));
vi.mock('./components/useRetrievalAvailability', () => ({
  default: () => ({
    graphRAGAvailable: false,
    hybridAvailable: false,
    availableModels: [],
    decision: null,
  }),
}));
vi.mock('../teams/ShareToTeamModal', () => ({ default: () => null }));
const reconnect = vi.hoisted(() => vi.fn());
vi.mock('../connectors/SignInAgainNotice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../connectors/SignInAgainNotice')>()),
  useSignInAgain: () => ({ reconnect, modals: null }),
}));
vi.mock('../upload/Upload', () => ({ default: () => null }));
vi.mock('../workspace/move/useMoveToWorkspace', () => {
  const hook = () => ({ menuOption: () => null, dialog: null });
  return { default: hook, useMoveToWorkspace: hook };
});
// Show the header tag the opened source receives.
vi.mock('../components/Chunks', () => ({
  default: function Chunks() {
    return <div data-testid="chunks">{useContext(SourceHeaderStatus)}</div>;
  },
}));

import { getDocsWithPagination } from '../preferences/preferenceApi';
import { SourceHeaderStatus } from '../components/tree/folderTrail';
import Sources from './Sources';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const THIS_YEAR = new Date().getFullYear();

const teamDoc = (syncPaused: SourceSyncPaused | null): Doc =>
  ({
    id: 'team-1',
    name: 'Carrier onboarding pack',
    date: '',
    model: '',
    type: 'remote',
    syncFrequency: 'daily',
    origin: 'team',
    access: 'editor',
    allowed_actions: ['use', 'edit'],
    workspace: { kind: 'team', team_id: 't1' },
    created_by: { user_id: 'dana', label: 'Dana' },
    sync_paused: syncPaused,
  }) as Doc;

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  localStorage.clear();
  reconnect.mockClear();
  syncUpdates.events.length = 0;
  syncUpdates.dispatch.mockResolvedValue([]);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  document.body.innerHTML = '';
  vi.mocked(getDocsWithPagination).mockReset();
});

const mount = async (doc: Doc) => {
  vi.mocked(getDocsWithPagination).mockResolvedValue({
    docs: [doc],
    totalDocuments: 1,
    totalPages: 1,
    currentPage: 1,
    nextCursor: '',
  } as never);
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={['/settings/knowledge']}>
        <Sources paginatedDocuments={[doc]} handleDeleteDocument={vi.fn()} />
      </MemoryRouter>,
    );
  });
  await act(async () => undefined);
};

async function hint(selector = '[data-sync-paused]') {
  const tag = card()?.querySelector<HTMLElement>(
    selector ? selector + ' [data-status-level]' : '[data-status-level]',
  );
  expect(tag?.tabIndex).toBe(0);
  await act(async () => tag?.focus());
  return document.querySelector('[role="tooltip"]')?.textContent;
}
const card = () =>
  container
    .querySelector<HTMLElement>('button[aria-label="Carrier onboarding pack"]')
    ?.closest<HTMLElement>('[data-slot="card"]');

const openSource = () =>
  act(async () =>
    container
      .querySelector<HTMLButtonElement>(
        'button[aria-label="Carrier onboarding pack"]',
      )!
      .click(),
  );

it('keeps the GraphRAG meta item beside the build progress tag', async () => {
  await mount({
    ...teamDoc(null),
    config: { kind: 'graphrag' } as Doc['config'],
  });
  expect(
    card()?.querySelector('[data-status-level=progress]')?.textContent,
  ).toBe('settings.sources.graphrag.buildingPct(pct=50)');
  expect(card()?.querySelector('[data-slot=meta-item]')?.textContent).toBe(
    'settings.sources.graphrag.badge',
  );
});

describe('a team source whose scheduled sync nobody can pay for', () => {
  it('says so on its card, in the warning tone', async () => {
    await mount(teamDoc({ reason: 'sync_no_payer', since: null }));
    const line = card()?.querySelector('[data-sync-paused]');
    expect(line?.textContent).toBe('settings.connectors.detail.paused');
    expect(await hint()).toBe('settings.sources.syncPaused.noPayer');
    expect(line?.querySelector('[data-status-level=warning]')).toBeTruthy();
  });

  it('adds since when', async () => {
    await mount(
      teamDoc({
        reason: 'sync_no_payer',
        since: `${THIS_YEAR}-11-12T08:00:00Z`,
      }),
    );
    expect(await hint()).toMatch(
      /^settings\.sources\.syncPaused\.noPayerSince\(date=.+\)$/,
    );
  });

  it('words a reason it does not know plainly', async () => {
    await mount(teamDoc({ reason: 'sync_something_else', since: null }));
    expect(await hint()).toBe('settings.sources.syncPaused.other');
  });

  it('says nothing when the sync runs', async () => {
    await mount(teamDoc(null));
    expect(card()).toBeTruthy();
    expect(container.querySelector('[data-sync-paused]')).toBeNull();
  });

  it('says so above the opened source', async () => {
    await mount(teamDoc({ reason: 'sync_no_payer', since: null }));
    await openSource();
    expect(container.querySelector('[data-testid="chunks"]')).not.toBeNull();
    const alert = container.querySelector('[data-variant="warning"]');
    expect(alert?.textContent).toContain('settings.sources.syncPaused.noPayer');
  });
});

// A team source that syncs through an account connected for the team: why
// it doesn't sync, naming whoever connected it.
describe('a team source whose team account is paused', () => {
  it('says no sync runs while whoever connected it is gone', async () => {
    await mount(
      teamDoc({
        reason: 'payer_left',
        until: null,
        left_team: true,
        connection_id: 'team-conn',
      }),
    );
    expect(await hint()).toBe(
      'settings.sources.syncPaused.account(reason=payer.common.pause.payerLeftTeam(name=Lena,team=Operations))',
    );
  });

  it('says only the schedule waits while they are out of allowance', async () => {
    await mount(
      teamDoc({
        reason: 'payer_out_of_allowance',
        until: `${THIS_YEAR}-12-01T00:00:00Z`,
        left_team: null,
        connection_id: 'team-conn',
      }),
    );
    expect(await hint()).toMatch(
      /^settings\.sources\.syncPaused\.scheduled\(reason=payer\.common\.pause\.outOfAllowance\(name=Lena,date=.+\)\)$/,
    );
  });

  it('still words the pause when the connection is not listed', async () => {
    await mount(
      teamDoc({
        reason: 'owner_inactive',
        until: null,
        left_team: null,
        connection_id: 'gone',
      }),
    );
    expect(await hint()).toBe(
      'settings.sources.syncPaused.account(reason=payer.common.pause.ownerInactive)',
    );
  });
});

// One status line per source, worst first: a sync that paused itself after
// failing, else a source that is indexed but not whole.
describe('a source that paused itself, is partly indexed, or had OCR skipped', () => {
  const PARTIAL = {
    state: 'partial' as const,
    indexed_files: 3120,
    total_files: 4048,
    skipped_files: 928,
    indexed_tokens: 19_900_000,
    limit: 20_000_000,
  };
  const SKIPPED = { reason: 'budget', files: 214, since: null };
  const status = () => card()?.querySelector('[data-source-status]');

  it('keeps the pause, sign-in and partial index in a failed ingest hint and explains the pause on open', async () => {
    await mount({
      ...teamDoc({ reason: 'sync_no_payer', since: null }),
      ingestStatus: 'failed',
      connectionId: 'admin',
      ingest_limit: PARTIAL,
    });
    const tags = card()?.querySelectorAll('[data-status-level]');
    expect(tags).toHaveLength(1);
    expect(tags?.[0].textContent).toBe('settings.sources.ingestFailed');
    const detail = await hint('');
    expect(detail).toContain('settings.sources.syncPaused.noPayer');
    expect(detail).toContain('settings.connectors.status.needsReconnecting');
    expect(detail).toContain('settings.sources.status.partial(');
    await openSource();
    expect(
      container.querySelector(
        '[data-testid="chunks"] [data-status-level=danger]',
      )?.textContent,
    ).toBe('settings.sources.ingestFailed');
    expect(
      container.querySelector('[data-slot=alert][data-variant=destructive]')
        ?.textContent,
    ).toContain('settings.sources.syncedIngestFailedNotice');
    expect(
      container.querySelector('[data-slot=alert][data-variant=warning]')
        ?.textContent,
    ).toContain('settings.sources.syncPaused.noPayer');
    expect(container.textContent).not.toContain(
      'settings.sources.ingestFailedNotice',
    );
  });

  it.each(['admin', 'editor'])(
    'explains the reconnect tag on a partial source and respects %s access',
    async (connectionId) => {
      await mount({ ...teamDoc(null), connectionId, ingest_limit: PARTIAL });
      expect(card()?.querySelector('[data-status-level]')?.textContent).toBe(
        'settings.connectors.status.needsReconnecting',
      );
      expect(await hint('')).toContain('settings.sources.status.partial(');
      await openSource();
      expect(
        container.querySelector(
          '[data-testid="chunks"] [data-status-level=warning]',
        )?.textContent,
      ).toBe('settings.connectors.status.needsReconnecting');
      const alert = container.querySelector(
        '[data-slot=alert][data-variant=warning]',
      );
      const button = alert?.querySelector('button');
      if (connectionId === 'admin') {
        expect(button?.textContent).toBe(
          'settings.connectors.status.reconnect',
        );
        await act(async () => button!.click());
        expect(reconnect).toHaveBeenCalledWith(
          expect.objectContaining({ id: connectionId, owner: 'team' }),
        );
      } else {
        expect(button).toBeNull();
        expect(alert?.textContent).toContain(
          'settings.connectors.detail.syncRefusedReconnect',
        );
      }
    },
  );

  it('says why its sync paused, with the numbers', async () => {
    await mount(
      teamDoc({
        reason: 'too_big_estimated',
        since: null,
        detail: { tokens: 84_100_000, limit: 20_000_000 },
      }),
    );
    expect(await hint()).toBe(
      'settings.sources.syncPaused.tooBigEstimated(tokens=84M,limit=20M)',
    );
  });

  it('says how much of a partly indexed source is in', async () => {
    await mount({ ...teamDoc(null), ingest_limit: PARTIAL });
    expect(status()?.getAttribute('data-source-status')).toBe('partial');
    expect(await hint('[data-source-status]')).toContain(
      'settings.sources.status.partial(indexed=3,120,total=4,048,limit=20M)',
    );
    expect(status()?.querySelector('[data-status-level=warning]')).toBeTruthy();
    expect(await hint('[data-source-status]')).toContain(
      'settings.sources.status.partialHint',
    );
  });

  it('shows the retained S3 warning on the card and names the file once on open', async () => {
    await mount({
      ...teamDoc(null),
      type: 's3',
      s3_skipped: { files: 1, retained: 1 },
    });
    expect(status()?.getAttribute('data-source-status')).toBe('s3Skipped');
    expect(await hint('[data-source-status]')).toContain(
      'settings.sources.s3Skipped.searchable',
    );
    await openSource();
    const notices = container.querySelectorAll(
      '[data-source-status="s3Skipped"][role="note"]',
    );
    expect(notices).toHaveLength(1);
    expect(notices[0].textContent).toContain('docs/old.md');
    expect(notices[0].textContent).toContain(
      'settings.sources.s3Skipped.remove',
    );
  });

  it('refreshes an open S3 source after failed, unchanged and recovered syncs', async () => {
    const doc = { ...teamDoc(null), type: 's3' };
    await mount(doc);
    await openSource();
    const notice = () =>
      container.querySelector('[data-source-status="s3Skipped"][role="note"]');
    expect(notice()).toBeNull();

    const payload = { source_id: doc.id, loader: 's3', operation: 'sync' };
    syncUpdates.dispatch.mockResolvedValue([
      { ...doc, s3_skipped: { files: 1, retained: 1 } },
    ]);
    syncUpdates.events.unshift({ type: 'source.ingest.failed', payload });
    await mount(doc);
    expect(notice()?.textContent).toContain('docs/old.md');

    syncUpdates.events.unshift({
      type: 'source.ingest.completed',
      payload: { ...payload, no_changes: true },
    });
    await mount(doc);
    expect(notice()?.textContent).toContain('docs/old.md');

    syncUpdates.dispatch.mockResolvedValue([{ ...doc, s3_skipped: null }]);
    syncUpdates.events.unshift({ type: 'source.ingest.completed', payload });
    await mount(doc);
    expect(notice()).toBeNull();
  });

  it('keeps language and file details visible even beside a token limit', async () => {
    const ocr_language_warning = {
      unavailable: ['chi_sim'],
      files: ['dir/mixed.pdf', 'image.png'],
    };
    await mount({ ...teamDoc(null), ocr_language_warning });
    expect(status()?.getAttribute('data-source-status')).toBe('ocrLanguages');
    expect(await hint('[data-source-status]')).toContain('chi_sim');
    await mount({
      ...teamDoc(null),
      ocr_language_warning,
      ingest_limit: PARTIAL,
    });
    await openSource();
    const alert = container.querySelector(
      '[data-source-status="ocrLanguages"]',
    );
    expect(alert?.textContent).toContain('dir/mixed.pdf');
    expect(alert?.textContent).toContain('image.png');
    expect(alert?.textContent).toContain('ocrLanguageWarning.retrySource');
    expect(
      container.querySelector('[data-source-status="partial"]'),
    ).toBeTruthy();
  });

  it('counts the files whose OCR was skipped', async () => {
    await mount({ ...teamDoc(null), ocr_skipped: SKIPPED });
    expect(status()?.getAttribute('data-source-status')).toBe('ocrSkipped');
    expect(await hint('[data-source-status]')).toContain(
      'settings.sources.status.ocrSkippedBudget(count=214,files=214)',
    );
  });

  it('shows one line: the pause before the partial index, the partial index before skipped OCR', async () => {
    await mount({
      ...teamDoc({
        reason: 'repeated_failures',
        since: null,
        detail: { count: 3 },
      }),
      ingest_limit: PARTIAL,
      ocr_skipped: SKIPPED,
    });
    const details = await hint();
    expect(details).toContain(
      'settings.sources.syncPaused.repeatedFailures(count=3)',
    );
    expect(details).toContain('settings.sources.status.partial(');
    expect(status()).toBeNull();
    expect(card()?.querySelector('[data-status-level=danger]')).toBeTruthy();

    await mount({
      ...teamDoc(null),
      ingest_limit: PARTIAL,
      ocr_skipped: SKIPPED,
    });
    expect(card()?.querySelectorAll('[data-source-status]').length).toBe(1);
    expect(status()?.getAttribute('data-source-status')).toBe('partial');
  });

  it('says it above the opened source, with what to do', async () => {
    await mount({ ...teamDoc(null), ingest_limit: PARTIAL });
    await openSource();
    const alert = container.querySelector('[data-source-status="partial"]');
    expect(alert?.textContent).toContain('settings.sources.status.partial(');
    expect(alert?.textContent).toContain('settings.sources.status.partialHint');
  });
});
