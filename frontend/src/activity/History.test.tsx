import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

const activity = vi.hoisted(() => ({ history: vi.fn(), now: vi.fn() }));
vi.mock('../api/services/activityService', () => ({ default: activity }));
const jobs = vi.hoisted(() => ({ getJobResult: vi.fn() }));
vi.mock('../api/services/backgroundService', () => ({ default: jobs }));
const schedules = vi.hoisted(() => ({ getRun: vi.fn() }));
vi.mock('../api/services/schedulesService', () => ({ default: schedules }));
const traces = vi.hoisted(() => ({ last: null as unknown }));
vi.mock('../settings/traces/TraceSheet', () => ({
  default: ({ traceRef }: { traceRef: unknown }) => {
    traces.last = traceRef;
    return null;
  },
}));
const requests = vi.hoisted(() => ({
  get: vi.fn(),
  answer: vi.fn(),
  cancel: vi.fn(),
}));
vi.mock('../api/services/personRequestsService', () => ({
  default: requests,
  PersonRequestError: class extends Error {},
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}));

import { TooltipProvider } from '@/components/ui/tooltip';

import userService from '../api/services/userService';
import actionToastReducer from '../notifications/actionToastSlice';
import activityReducer, { loadActivityNow } from './activitySlice';
import History, { formatDuration } from './History';
import type { HistoryRun } from './historyTypes';
import type { NowSnapshot } from './types';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const run = (overrides: Partial<HistoryRun>): HistoryRun => ({
  kind: 'schedule',
  id: 'r1',
  title: 'Daily support digest',
  agent_id: 'a1',
  agent_name: 'Support Assistant',
  conversation_id: null,
  conversation_name: null,
  trigger: 'cron',
  status: 'success',
  at: new Date().toISOString(),
  duration_ms: 11_100,
  tokens: 2870,
  schedule_id: 's1',
  trace_id: null,
  workflow_run_id: null,
  error_type: null,
  error: null,
  ...overrides,
});

const PAGE = {
  runs: [
    run({}),
    run({
      kind: 'webhook',
      id: 't1',
      title: 'Carrier onboarding',
      status: 'failed',
      trigger: 'webhook',
      schedule_id: null,
      trace_id: 't1',
    }),
  ],
  has_more: false,
};

describe('History page', () => {
  let container: HTMLDivElement;
  let root: Root;
  const runDetail = {
    run: {
      id: 'r1',
      schedule_id: 's1',
      status: 'success',
      scheduled_for: new Date().toISOString(),
      trigger_source: 'cron',
      output_truncated: false,
      prompt_tokens: 0,
      generated_tokens: 0,
    },
  };
  beforeEach(() => {
    jobs.getJobResult.mockReset();
    activity.history.mockReset().mockResolvedValue(PAGE);
    schedules.getRun.mockReset().mockResolvedValue(runDetail);
    traces.last = null;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async () => {
    const store = configureStore({
      reducer: {
        activity: activityReducer,
        actionToast: actionToastReducer,
        preference: () => ({ token: 'tok' }),
      },
    });
    await act(async () => {
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MemoryRouter>
              <History />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });
    return store;
  };
  const row = (kind: string) =>
    container.querySelector<HTMLTableRowElement>(
      `tr[data-kind="${kind}"]`,
    ) as HTMLTableRowElement;
  const titles = () =>
    Array.from(container.querySelectorAll('tr[data-kind]')).map(
      (tr) => tr.querySelector('td:nth-child(2)')?.textContent,
    );
  // One end for every named run, on every page: a refresh moves a listed run
  // whose end changed, so ends read from the clock as each run is built would
  // move `a` above `n` whenever a millisecond passes between them.
  const NAMED_AT = new Date().toISOString();
  const named = (...names: string[]) =>
    names.map((name) => run({ id: name, title: name, at: NAMED_AT }));
  /** A history call that resolves when the test says so. */
  const deferred = () => {
    let resolve!: (page: { runs: HistoryRun[]; has_more: boolean }) => void;
    const promise = new Promise<{ runs: HistoryRun[]; has_more: boolean }>(
      (r) => (resolve = r),
    );
    return { promise, resolve };
  };
  const clickLoadMore = () =>
    act(async () =>
      (
        Array.from(container.querySelectorAll('button')).find(
          (b) => b.textContent === 'activity.history.loadMore',
        ) as HTMLElement
      ).click(),
    );
  const clickKind = (kind: string) =>
    act(async () =>
      (
        Array.from(container.querySelectorAll('[role="radio"]')).find(
          (b) => b.textContent === `activity.history.kindFilters.${kind}`,
        ) as HTMLElement
      ).click(),
    );
  const EMPTY_SNAPSHOT: NowSnapshot = {
    running: [],
    needs_you: [],
    up_next: [],
    approval_conversations: [],
    failed_conversations: [],
    stats: { next_24h: 0, failed_24h: 0 },
  };
  const newSnapshot = (store: Awaited<ReturnType<typeof render>>) =>
    act(async () => {
      store.dispatch(loadActivityNow.fulfilled(EMPTY_SNAPSHOT, 'req', 'event'));
    });

  it('lists runs under a day heading', async () => {
    await render();
    expect(container.textContent).toContain('activity.calendar.today');
    expect(row('schedule').textContent).toContain('Daily support digest');
    expect(row('schedule').textContent).toContain('11s');
    expect(row('webhook').textContent).toContain(
      'activity.history.status.failed',
    );
  });

  it('heads an older day day-first in English', async () => {
    const older = new Date();
    older.setDate(older.getDate() - 4);
    older.setHours(12, 0, 0, 0);
    activity.history.mockResolvedValue({
      runs: [run({ at: older.toISOString() })],
      has_more: false,
    });
    await render();
    expect(container.textContent).toContain(
      new Intl.DateTimeFormat('en-GB', {
        weekday: 'long',
        day: 'numeric',
        month: 'long',
      }).format(older),
    );
  });

  it('carries a cut-off title and names in full', async () => {
    activity.history.mockResolvedValue({
      runs: [run({ conversation_name: 'Rotterdam port' })],
      has_more: false,
    });
    await render();
    const cells = row('schedule').querySelectorAll('td');
    expect(cells[1].querySelector('[title]')?.getAttribute('title')).toBe(
      'Daily support digest',
    );
    expect(cells[2].querySelector('[title]')?.getAttribute('title')).toBe(
      'Support Assistant · Rotterdam port',
    );
  });

  it('shows what an agent saved to its memory, and why it could not', async () => {
    const memory = (overrides: Partial<HistoryRun>) =>
      run({
        kind: 'memory',
        title: null,
        trigger: 'turn',
        schedule_id: null,
        tokens: null,
        ...overrides,
      });
    activity.history.mockResolvedValue({
      runs: [
        memory({
          id: 'u1',
          memory_changes: [
            {
              path: '/profile.md',
              action: 'updated',
              text: 'Lives in Lisbon.',
            },
            { path: '/old.md', action: 'created', text: null },
          ],
        }),
        memory({
          id: 'u2',
          status: 'failed',
          error_type: 'no_model',
          memory_changes: [],
        }),
      ],
      has_more: false,
    });
    await render();
    const [saved, failed] = titles();
    expect(saved).toContain('activity.history.kind.memory');
    expect(saved).toContain(
      'activity.history.memory.updated: Lives in Lisbon. · activity.history.memory.created',
    );
    expect(failed).toContain('activity.history.memory.errors.no_model');
    // One line has room for "Updated…" alone: what was saved wraps.
    const line = container.querySelector(
      '[data-kind="memory"] [title*="Lives in Lisbon."]',
    )!;
    expect(line.className).not.toContain('line-clamp-1');
  });

  it('opens a scheduled run in its details', async () => {
    await render();
    await act(async () => row('schedule').click());
    expect(schedules.getRun).toHaveBeenCalledWith('s1', 'r1', 'tok');
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
      'agents.schedules.runDetails.title',
    );
  });

  it.each(['resolves', 'rejects'])(
    'keeps only the selected job when an earlier schedule lookup %s',
    async (outcome) => {
      activity.history.mockResolvedValue({
        runs: [run({}), run({ kind: 'job', id: 'j1', schedule_id: null })],
        has_more: false,
      });
      jobs.getJobResult.mockResolvedValue({
        job_id: 'j1',
        status: 'completed',
        result: 'Job output',
      });
      const detail = Promise.withResolvers<typeof runDetail>();
      schedules.getRun.mockReturnValueOnce(detail.promise);
      const store = await render();
      await act(async () => row('schedule').click());
      expect(schedules.getRun).toHaveBeenCalledTimes(1);
      await act(async () => row('job').click());
      await act(async () => {
        if (outcome === 'resolves') detail.resolve(runDetail);
        else detail.reject(new Error('gone'));
      });
      const panels = document.querySelectorAll('[role="dialog"]');
      expect(panels).toHaveLength(1);
      expect(panels[0].textContent).toContain('Job output');
      expect(store.getState().actionToast.current).toBeNull();
    },
  );

  it('opens the stored job output and files in History, leaving the chat and requests alone', async () => {
    activity.history.mockResolvedValue({
      runs: [run({ kind: 'job', id: 'j1', conversation_id: 'c1' })],
      has_more: false,
    });
    jobs.getJobResult.mockResolvedValue({
      job_id: 'j1',
      conversation_id: 'c1',
      status: 'completed',
      result: '<strong>42</strong>',
      artifacts: [{ id: 'a1', filename: 'report.csv' }],
    });
    await render();
    expect(jobs.getJobResult).not.toHaveBeenCalled();
    await act(async () => row('job').click());
    expect(jobs.getJobResult).toHaveBeenCalledWith('j1', 'tok');
    const panel = document.querySelector('[role="dialog"]');
    expect(panel?.textContent).toContain('<strong>42</strong>');
    expect(panel?.textContent).toContain('report.csv');
    expect(panel?.querySelector('a')?.getAttribute('href')).toBe('/c/c1');
    expect(row('job').getAttribute('aria-current')).toBe('true');
    const file = vi
      .spyOn(userService, 'getDocumentArtifact')
      .mockResolvedValueOnce(
        Response.json({
          success: true,
          artifact: {
            id: 'a1',
            kind: 'data',
            title: 'report.csv',
            current_version: 1,
            versions: [
              { version: 1, filename: 'report.csv', preview_text: 'Total,42' },
            ],
          },
        }),
      );
    await act(async () =>
      panel?.querySelector<HTMLButtonElement>('[data-artifact-open]')?.click(),
    );
    expect(file).toHaveBeenCalledWith('a1', 'tok');
    file.mockRestore();
    expect(panel?.textContent).toContain('Total,42');
    await act(async () =>
      panel
        ?.querySelector<HTMLButtonElement>(
          '[aria-label="backgroundJobs.result.back"]',
        )
        ?.click(),
    );
    expect(panel?.textContent).toContain('<strong>42</strong>');
    expect(jobs.getJobResult).toHaveBeenCalledTimes(1);
    expect(requests.answer).not.toHaveBeenCalled();
    expect(requests.cancel).not.toHaveBeenCalled();
  });

  it('allows a read retry and shows a failed job’s error', async () => {
    activity.history.mockResolvedValue({
      runs: [run({ kind: 'job', status: 'failed', conversation_id: 'c2' })],
      has_more: false,
    });
    jobs.getJobResult
      .mockRejectedValueOnce(new Error('gone'))
      .mockResolvedValueOnce({
        job_id: 'r1',
        status: 'failed',
        error: 'No rows found',
      });
    await render();
    await act(async () => row('job').click());
    const alert = document.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('backgroundJobs.result.loadError');
    await act(async () => alert?.querySelector('button')?.click());
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
      'No rows found',
    );
    expect(jobs.getJobResult).toHaveBeenCalledTimes(2);
  });

  it('says a run that fails to open in a toast, leaving the list alone', async () => {
    activity.history.mockResolvedValue({ ...PAGE, has_more: true });
    const store = await render();
    schedules.getRun.mockRejectedValueOnce(new Error('gone'));
    await act(async () => row('schedule').click());
    expect(store.getState().actionToast.current).toMatchObject({
      variant: 'destructive',
      message: 'activity.history.runLoadError',
    });
    expect(container.textContent).not.toContain('pagination.olderFailed');
    expect(
      Array.from(container.querySelectorAll('button')).some(
        (b) => b.textContent === 'activity.history.loadMore',
      ),
    ).toBe(true);
  });

  it('opens a webhook run as its trace', async () => {
    await render();
    await act(async () => row('webhook').click());
    expect(traces.last).toEqual({ field: 'id', value: 't1' });
  });

  it('asks again for one kind', async () => {
    await render();
    const webhooks = Array.from(
      container.querySelectorAll('[role="radio"]'),
    ).find(
      (b) => b.textContent === 'activity.history.kindFilters.webhook',
    ) as HTMLElement;
    await act(async () => webhooks.click());
    expect(activity.history.mock.calls.at(-1)?.[0]).toMatchObject({
      kind: 'webhook',
      offset: 0,
    });
  });

  it('keeps loaded pages when the snapshot changes, adding new runs on top', async () => {
    activity.history
      .mockReset()
      .mockResolvedValueOnce({ runs: named('a', 'b'), has_more: true })
      .mockResolvedValueOnce({ runs: named('c', 'd'), has_more: false })
      .mockResolvedValueOnce({ runs: named('n', 'a'), has_more: true });
    const store = await render();
    await clickLoadMore();
    expect(titles()).toEqual(['a', 'b', 'c', 'd']);

    await newSnapshot(store);
    expect(activity.history.mock.calls.at(-1)?.[0]).toMatchObject({
      offset: 0,
    });
    expect(titles()).toEqual(['n', 'a', 'b', 'c', 'd']);
    // The last page was already reached; a refresh doesn't bring the button back.
    expect(container.textContent).not.toContain('activity.history.loadMore');
  });

  it('updates a listed run the refresh brings again, moved to when it ended', async () => {
    const earlier = new Date(Date.now() - 3_600_000).toISOString();
    const delivery = run({
      kind: 'webhook',
      id: 't1',
      title: 'Refund Desk',
      trigger: 'webhook',
      schedule_id: null,
      trace_id: 't1',
      status: 'waiting',
      at: earlier,
    });
    const digest = run({
      id: 'r1',
      title: 'digest',
      at: new Date(Date.now() - 60_000).toISOString(),
    });
    activity.history
      .mockReset()
      .mockResolvedValueOnce({ runs: [digest, delivery], has_more: false })
      // The delivery resumed: same id, its last trace and end are new.
      .mockResolvedValueOnce({
        runs: [
          run({ id: 'n', title: 'n', at: new Date().toISOString() }),
          {
            ...delivery,
            status: 'success',
            trace_id: 't9',
            at: new Date(Date.now() - 30_000).toISOString(),
          },
          digest,
        ],
        has_more: false,
      });
    const store = await render();
    expect(titles()).toEqual(['digest', 'Refund Desk']);

    await newSnapshot(store);
    expect(titles()).toEqual(['n', 'Refund Desk', 'digest']);
    const resumed = row('webhook');
    expect(resumed.textContent).toContain('activity.history.status.success');
    expect(resumed.textContent).not.toContain(
      'activity.history.status.waiting',
    );
    await act(async () => resumed.click());
    expect(traces.last).toEqual({ field: 'id', value: 't9' });
  });

  it('keeps the newer refresh when an older overlapping one answers last', async () => {
    const delivery = run({
      kind: 'webhook',
      id: 't1',
      title: 'Refund Desk',
      trigger: 'webhook',
      schedule_id: null,
      trace_id: 't1',
      status: 'waiting',
      at: new Date(Date.now() - 3_600_000).toISOString(),
    });
    const digest = run({ id: 'r1', title: 'digest' });
    activity.history
      .mockReset()
      .mockResolvedValueOnce({ runs: [digest, delivery], has_more: false });
    const store = await render();
    const older = deferred();
    const newer = deferred();
    activity.history
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);
    await newSnapshot(store);
    await newSnapshot(store);
    await act(async () =>
      newer.resolve({
        runs: [digest, { ...delivery, status: 'success', trace_id: 't9' }],
        has_more: false,
      }),
    );
    expect(row('webhook').textContent).toContain(
      'activity.history.status.success',
    );
    await act(async () =>
      older.resolve({ runs: [digest, delivery], has_more: false }),
    );
    expect(row('webhook').textContent).toContain(
      'activity.history.status.success',
    );
  });

  it("shows loading, not the last filter's runs, while a new filter loads", async () => {
    await render();
    activity.history.mockReturnValueOnce(deferred().promise);
    await clickKind('webhook');
    expect(
      container.querySelector('[data-slot="loading-state"]'),
    ).not.toBeNull();
    expect(titles()).toEqual([]);
  });

  it('retries a filter that failed to load from its start', async () => {
    await render();
    activity.history.mockRejectedValueOnce(new Error('down'));
    await clickKind('webhook');
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'activity.history.loadError',
    );
    expect(titles()).toEqual([]);

    activity.history.mockResolvedValueOnce({
      runs: named('webhook run'),
      has_more: false,
    });
    const retry = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    )!;
    await act(async () => retry.click());
    expect(activity.history.mock.calls.at(-1)?.[0]).toMatchObject({
      kind: 'webhook',
      offset: 0,
    });
    expect(titles()).toEqual(['webhook run']);
  });

  it('shows the latest filter when an older request answers last', async () => {
    const webhooks = deferred();
    const jobs = deferred();
    await render();
    activity.history
      .mockReturnValueOnce(webhooks.promise)
      .mockReturnValueOnce(jobs.promise);
    await clickKind('webhook');
    await clickKind('job');

    await act(async () =>
      jobs.resolve({ runs: named('job run'), has_more: false }),
    );
    await act(async () =>
      webhooks.resolve({ runs: named('webhook run'), has_more: false }),
    );
    expect(titles()).toEqual(['job run']);
  });

  it.each([
    ['refresh first', ['head', 'more']],
    ['load more first', ['more', 'head']],
  ])(
    'lists each run once when a refresh and Load more overlap (%s)',
    async (_, order) => {
      activity.history
        .mockReset()
        .mockResolvedValueOnce({ runs: named('a', 'b'), has_more: true });
      const store = await render();
      const more = deferred();
      const head = deferred();
      activity.history
        .mockReturnValueOnce(more.promise)
        .mockReturnValueOnce(head.promise);
      await clickLoadMore();
      await newSnapshot(store);

      // `n` landed between the two requests, so Load more's offset 2 now
      // starts at `b` again.
      const answers = {
        more: () => more.resolve({ runs: named('b', 'c'), has_more: true }),
        head: () => head.resolve({ runs: named('n', 'a'), has_more: true }),
      };
      for (const which of order as ('head' | 'more')[]) {
        await act(async () => answers[which]());
      }
      expect(titles()).toEqual(['n', 'a', 'b', 'c']);
    },
  );

  it('drops a pending Load more when a refresh starts the list over', async () => {
    activity.history
      .mockReset()
      .mockResolvedValueOnce({ runs: named('a', 'b'), has_more: true });
    const store = await render();
    const more = deferred();
    activity.history.mockReturnValueOnce(more.promise);
    await clickLoadMore();

    // A full page of new runs: nothing in common, so the list starts over.
    activity.history.mockResolvedValueOnce({
      runs: named('x', 'y'),
      has_more: true,
    });
    await newSnapshot(store);
    expect(titles()).toEqual(['x', 'y']);

    // Load more asked for offset 2 of the old list; its answer is stale.
    await act(async () => more.resolve({ runs: named('c'), has_more: false }));
    expect(titles()).toEqual(['x', 'y']);
    expect(container.textContent).toContain('activity.history.loadMore');
  });
});

describe('History requests', () => {
  let container: HTMLDivElement;
  let root: Root;
  const REQUEST = run({
    kind: 'request',
    id: 'q1',
    title: 'Approve refund over €500',
    agent_name: 'Refund Desk',
    trigger: 'step',
    status: 'answered',
    duration_ms: 1_800_000,
    tokens: null,
    schedule_id: null,
    request: {
      id: 'q1',
      kind: 'step',
      trigger: 'app',
      answer: { id: 'approve', label: 'Approve', is_first: true },
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
      comment: 'Duplicate confirmed.',
      source: {
        kind: 'workflow',
        name: 'Refund Desk',
        agent_id: 'a1',
        workflow_id: 'w1',
      },
      starter: { user_id: 'julia', label: 'julia@meridian.test' },
      deadline: new Date().toISOString(),
      created_at: new Date().toISOString(),
      you: { asked: true, is_starter: false },
    },
  });
  const rows = () =>
    Array.from(
      container.querySelectorAll<HTMLTableRowElement>('tr[data-kind]'),
    );
  const badgeOf = (tr: HTMLElement) =>
    tr.querySelector<HTMLElement>('[data-slot="badge"]')!;

  beforeEach(() => {
    requests.get.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async (runs: HistoryRun[]) => {
    activity.history.mockReset().mockResolvedValue({ runs, has_more: false });
    const store = configureStore({
      reducer: {
        activity: activityReducer,
        actionToast: actionToastReducer,
        preference: () => ({ token: 'tok' }),
      },
    });
    await act(async () => {
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MemoryRouter>
              <History />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });
  };

  it('lists a request with who answered and the comment, the first answer as success', async () => {
    await render([
      REQUEST,
      run({
        ...REQUEST,
        id: 'q2',
        request: {
          ...REQUEST.request!,
          id: 'q2',
          answer: { id: 'reject', label: 'Reject', is_first: false },
        },
      }),
    ]);
    const [approved, rejected] = rows();
    expect(approved.dataset.kind).toBe('request');
    expect(approved.querySelector('.lucide-user-check')).not.toBeNull();
    expect(approved.textContent).toContain('activity.history.kind.request');
    expect(approved.textContent).toContain('activity.history.trigger.step');
    expect(approved.textContent).toContain('activity.history.answeredBy');
    expect(approved.textContent).toContain('personRequests.quoted');
    // Duration is the time to answer.
    expect(approved.textContent).toContain('30m 0s');
    expect(badgeOf(approved).textContent).toBe('Approve');
    expect(badgeOf(approved).dataset.variant).toBe('success');
    expect(badgeOf(rejected).textContent).toBe('Reject');
    expect(badgeOf(rejected).dataset.variant).toBe('neutral');
  });

  it('says a request nobody answered expired, neutral', async () => {
    await render([
      run({
        ...REQUEST,
        status: 'expired',
        duration_ms: 3 * 86_400_000,
        request: {
          ...REQUEST.request!,
          answer: null,
          answered_by: null,
          comment: null,
        },
      }),
    ]);
    const [expired] = rows();
    expect(expired.textContent).toContain('activity.history.noAnswerIn');
    // The Duration reads in days, as "No answer in 3 days" does.
    const cells = expired.querySelectorAll('td');
    expect(cells[6].textContent).toBe('3d 0h');
    expect(badgeOf(expired).textContent).toBe(
      'activity.history.status.expired',
    );
    expect(badgeOf(expired).dataset.variant).toBe('warning');
  });

  it('says how long a run waited, and that one whose request expired is not a failure', async () => {
    await render([
      run({
        kind: 'workflow',
        id: 'w1',
        title: 'Refund Desk',
        workflow_run_id: 'w1',
        waited_ms: 1_800_000,
      }),
      run({
        kind: 'workflow',
        id: 'w2',
        title: 'Refund Desk',
        workflow_run_id: 'w2',
        status: 'expired',
        error_type: 'request_expired',
      }),
      run({
        kind: 'workflow',
        id: 'w3',
        title: 'Refund Desk',
        workflow_run_id: 'w3',
        status: 'cancelled',
        error_type: 'request_cancelled',
      }),
    ]);
    const [waited, expired, cancelled] = rows();
    expect(waited.textContent).toContain('activity.history.waited');
    expect(badgeOf(waited).dataset.variant).toBe('success');
    expect(badgeOf(expired).textContent).toBe(
      'activity.history.status.expired',
    );
    expect(badgeOf(expired).dataset.variant).toBe('warning');
    expect(badgeOf(cancelled).textContent).toBe(
      'activity.history.status.cancelled',
    );
    expect(badgeOf(cancelled).dataset.variant).toBe('neutral');
  });

  it('says a scheduled run a person denied a tool call of is denied, not a failure', async () => {
    await render([
      run({
        id: 'r2',
        title: 'Weekly carrier scorecard',
        status: 'denied',
        error_type: 'request_denied',
        error: "I can't file the scorecard: creating the task was denied.",
      }),
    ]);
    const [denied] = rows();
    expect(badgeOf(denied).textContent).toBe('activity.history.status.denied');
    expect(badgeOf(denied).dataset.variant).toBe('neutral');
  });

  it('filters by denied', async () => {
    await render([]);
    const trigger = container.querySelector<HTMLElement>(
      '[aria-label="activity.history.statusFilter"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
    });
    const denied = Array.from(
      document.body.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((o) => o.textContent === 'activity.history.statusFilters.denied');
    expect(denied).toBeDefined();
    await act(async () => denied!.click());
    expect(activity.history.mock.calls.at(-1)?.[0]).toMatchObject({
      status: 'denied',
      offset: 0,
    });
  });

  it.each([
    [true, 'warning'],
    [false, 'progress'],
    [undefined, 'progress'],
  ] as const)(
    'shows a waiting webhook for reader permission %s as %s',
    async (you_can_answer, level) => {
      await render([
        run({
          kind: 'webhook',
          id: 't2',
          title: 'Refund Desk',
          trigger: 'webhook',
          schedule_id: null,
          trace_id: 't2',
          workflow_run_id: 'w4',
          status: 'waiting',
          you_can_answer,
          waited_ms: 600_000,
        }),
      ]);
      const [waiting] = rows();
      expect(badgeOf(waiting).textContent).toBe(
        'activity.history.status.waiting',
      );
      expect(badgeOf(waiting).dataset.statusLevel).toBe(level);
      expect(waiting.textContent).toContain('activity.history.waited');
    },
  );

  it('asks for requests only under their filter', async () => {
    await render([REQUEST]);
    await act(async () =>
      (
        Array.from(container.querySelectorAll('[role="radio"]')).find(
          (b) => b.textContent === 'activity.history.kindFilters.request',
        ) as HTMLElement
      ).click(),
    );
    expect(activity.history.mock.calls.at(-1)?.[0]).toMatchObject({
      kind: 'request',
      offset: 0,
    });
  });

  it('opens a request in its panel, the row selected', async () => {
    requests.get.mockResolvedValue({
      id: 'q1',
      kind: 'step',
      status: 'answered',
      title: 'Approve refund over €500',
      message: 'Refund €640.00 to Halvorsen Logistics.',
      answers: [{ label: 'Approve', sourceHandle: 'approve' }],
      fields: [],
      details: {},
      workspace: { id: 't1', name: 'Customer Support' },
      source: REQUEST.request!.source,
      asked: [{ user_id: 'dana', label: 'dana@meridian.test' }],
      starter: REQUEST.request!.starter,
      trigger: 'app',
      deadline: new Date().toISOString(),
      created_at: new Date().toISOString(),
      closed_at: new Date().toISOString(),
      answer: { id: 'approve', label: 'Approve', is_first: true },
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
      answered_at: new Date().toISOString(),
      comment: 'Duplicate confirmed.',
      field_values: {},
      you: {
        asked: true,
        is_starter: false,
        can_answer: false,
        can_cancel: false,
      },
    });
    await render([REQUEST]);
    await act(async () => rows()[0].click());
    expect(requests.get).toHaveBeenCalledWith('q1', 'tok');
    expect(rows()[0].getAttribute('aria-current')).toBe('true');
    const sheet = document.querySelector('[data-slot="sheet-content"]');
    expect(sheet?.textContent).toContain('Refund €640.00 to Halvorsen');
    // Answered: nothing to press.
    expect(sheet?.querySelector('[data-slot="panel-footer"]')).toBeNull();
  });
});

describe('formatDuration', () => {
  it('reads in seconds, minutes and hours', () => {
    expect(formatDuration(8_200, 'en')).toBe('8.2s');
    expect(formatDuration(130_000, 'en')).toBe('2m 10s');
    expect(formatDuration(3_840_000, 'en')).toBe('1h 4m');
    expect(formatDuration(null, 'en')).toBe('');
  });

  it('reads in days once a run took a day or more (a request waits days)', () => {
    expect(formatDuration(3 * 86_400_000, 'en')).toBe('3d 0h');
    expect(formatDuration(86_400_000 + 5 * 3_600_000, 'en')).toBe('1d 5h');
    expect(formatDuration(23 * 3_600_000 + 59 * 60_000, 'en')).toBe('23h 59m');
  });

  it('rounds to whole seconds before splitting minutes', () => {
    // Rounding the remainder alone read 119.6 s as "1 m 60 s".
    expect(formatDuration(119_600, 'en')).toBe('2m 0s');
    expect(formatDuration(59_700, 'en')).toBe('1m 0s');
  });

  it("writes the units in the reader's language", () => {
    expect(formatDuration(130_000, 'ru')).toBe('2 мин 10 с');
    expect(formatDuration(130_000, 'de')).toBe('2 Min. 10 Sek.');
  });
});
