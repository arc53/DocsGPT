import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

import type { Doc } from '../models/misc';
import type { SourceSyncPaused } from '../payer/types';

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
  useDispatch: () => vi.fn(),
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({
      preference: { token: null, sourceDocs: [] },
      upload: { tasks: [] },
      graphBuild: { builds: {} },
      connectors: {
        connections: [],
        loaded: true,
        startedSyncs: [],
        // The team's Drive, connected by Lena.
        teams: {
          t1: {
            catalog: [],
            connections: [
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
      notifications: { recentEvents: [] },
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
vi.mock('../api/services/userService', () => ({ default: {} }));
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
vi.mock('../connectors/SignInAgainNotice', () => ({
  useSignInAgain: () => ({ reconnect: vi.fn(), modals: null }),
}));
vi.mock('../upload/Upload', () => ({ default: () => null }));
vi.mock('../workspace/move/useMoveToWorkspace', () => {
  const hook = () => ({ menuOption: () => null, dialog: null });
  return { default: hook, useMoveToWorkspace: hook };
});
// The source's own view is tested on its own; here it only has to open.
vi.mock('../components/Chunks', () => ({
  default: () => <div data-testid="chunks" />,
}));

import { getDocsWithPagination } from '../preferences/preferenceApi';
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
    selector + ' [data-status-level]',
  );
  expect(tag?.tabIndex).toBe(0);
  await act(async () => tag?.focus());
  return document.querySelector('[role="tooltip"]')?.textContent;
}
const card = () =>
  container
    .querySelector<HTMLElement>('button[aria-label="Carrier onboarding pack"]')
    ?.closest<HTMLElement>('[data-slot="card"]');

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
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>(
          'button[aria-label="Carrier onboarding pack"]',
        )!
        .click(),
    );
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
    expect(await hint()).toBe(
      'settings.sources.syncPaused.repeatedFailures(count=3)',
    );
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
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>(
          'button[aria-label="Carrier onboarding pack"]',
        )!
        .click(),
    );
    const alert = container.querySelector('[data-source-status="partial"]');
    expect(alert?.textContent).toContain('settings.sources.status.partial(');
    expect(alert?.textContent).toContain('settings.sources.status.partialHint');
  });
});
