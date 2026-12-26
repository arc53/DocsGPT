import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import {
  createMemoryRouter,
  MemoryRouter,
  RouterProvider,
} from 'react-router-dom';

const activity = vi.hoisted(() => ({ now: vi.fn(), stopMessage: vi.fn() }));
vi.mock('../api/services/activityService', () => ({ default: activity }));
const schedules = vi.hoisted(() => ({ setPaused: vi.fn() }));
vi.mock('../api/services/schedulesService', () => ({ default: schedules }));
const requests = vi.hoisted(() => ({
  get: vi.fn(),
  answer: vi.fn(),
  cancel: vi.fn(),
}));
vi.mock('../api/services/personRequestsService', () => ({
  default: requests,
  PersonRequestError: class extends Error {},
}));
const signInAgain = vi.hoisted(() => ({ reconnect: vi.fn() }));
vi.mock('../connectors/SignInAgainNotice', () => ({
  useSignInAgain: () => ({ reconnect: signInAgain.reconnect, modals: null }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    // Show the values interpolated into a row's labels.
    t: (
      key: string,
      opts?: {
        formatted?: string;
        tools?: string;
        name?: string;
        time?: string;
      },
    ) =>
      [key, opts?.formatted, opts?.tools, opts?.name, opts?.time]
        .filter(Boolean)
        .join(':'),
    i18n: { language: 'en' },
  }),
}));

import { TooltipProvider } from '@/components/ui/tooltip';

import { markConversationRead } from '../backgroundJobs/backgroundSlice';
import {
  sseEventReceived,
  type SSEEvent,
} from '../notifications/notificationsSlice';
import waitingReducer, { dismissWaiting } from '../notifications/waitingSlice';
import { formatDeadline } from '../utils/dateTimeUtils';
import { switchWorkspace } from '../workspace/workspaceSlice';
import ActivityNavBadge from './ActivityNavBadge';
import activityReducer, {
  activityListenerMiddleware,
  loadActivityNow,
  REFRESH_DEBOUNCE_MS,
} from './activitySlice';
import ConversationMark from './ConversationMark';
import Now from './Now';
import type { NowSnapshot, RequestItem } from './types';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const SNAPSHOT: NowSnapshot = {
  running: [
    {
      kind: 'chat',
      id: 'm1',
      message_id: 'm1',
      title: 'Nordhaven renewal prep',
      conversation_id: 'c1',
      agent_name: 'Support Assistant',
      status: 'streaming',
      started_at: new Date().toISOString(),
    },
    {
      kind: 'webhook',
      id: 'w1',
      title: 'Customer Renewal Desk',
      agent_id: 'a3',
      agent_name: 'Customer Renewal Desk',
      started_at: new Date().toISOString(),
      workflow: true,
      workflow_progress: {
        done: 2,
        total: 5,
        current: { node_id: 'n3', title: 'Draft renewal email', type: 'agent' },
      },
    },
    {
      kind: 'api',
      id: 'api:a5',
      title: 'Support bot',
      agent_id: 'a5',
      agent_name: 'Support bot',
      count: 3,
      started_at: new Date().toISOString(),
    },
    {
      kind: 'workflow',
      id: 'r1',
      title: 'Triage desk',
      agent_id: 'a4',
      started_at: new Date().toISOString(),
      workflow_progress: {
        done: 1,
        total: null,
        current: { node_id: 'n2', title: 'Classify', type: 'agent' },
      },
    },
    {
      kind: 'ingest',
      id: 's1',
      source_id: 's1',
      title: 'Carrier handbook 2026.pdf',
      operation: 'sync',
      stage: 'embedding',
      progress: 0.28,
      embedded_chunks: 34,
      total_chunks: 120,
    },
    {
      kind: 'ingest',
      id: 's2',
      source_id: 's2',
      title: 'Rate cards Q4',
      operation: 'upload',
      stage: 'reading',
      progress: null,
      started_at: new Date(Date.now() - 95_000).toISOString(),
    },
  ],
  needs_you: [
    {
      kind: 'approval',
      id: 'approval:c2',
      conversation_id: 'c2',
      title: 'Vendor Renewal Decision',
      tools: ['send_email', 'http_request'],
      expires_at: new Date(Date.now() + 20 * 60_000).toISOString(),
    },
    {
      kind: 'schedule_paused',
      id: 'schedule:x1',
      schedule_id: 'x1',
      title: 'Prospect news scan',
      agent_id: 'a1',
      failures: 3,
    },
  ],
  up_next: [
    {
      kind: 'schedule',
      id: 'schedule:x2',
      schedule_id: 'x2',
      name: 'Daily support digest',
      agent_id: 'a2',
      agent_name: 'Support Assistant',
      trigger_type: 'recurring',
      next_run_at: new Date(Date.now() + 3_600_000).toISOString(),
      runs_in_window: 1,
    },
    {
      kind: 'sync',
      id: 'sync:daily',
      frequency: 'daily',
      next_run_at: new Date(Date.now() + 2 * 3_600_000).toISOString(),
      sources: ['Carrier portal', 'Rate cards'],
      blocked: ['Shared drive'],
      runs_in_window: 1,
    },
  ],
  approval_conversations: ['c2'],
  failed_conversations: [],
  stats: { next_24h: 1, failed_24h: 1 },
};

const makeStore = (snapshot: NowSnapshot = SNAPSHOT) => {
  const store = configureStore({
    reducer: {
      activity: activityReducer,
      preference: () => ({ token: 'tok' }),
      connectors: () => ({
        connections: [
          {
            id: 'k1',
            name: 'google_drive',
            display_name: 'Google Drive',
            account_label: 'lena@example.com',
            status: 'reconnect_needed',
          },
        ],
      }),
      monitors: () => ({ order: [], byId: {}, loading: false }),
      schedules: (state = {}) => state,
    },
  });
  store.dispatch(loadActivityNow.fulfilled(snapshot, 'req'));
  return store;
};

describe('Now page', () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    activity.stopMessage.mockReset().mockResolvedValue(undefined);
    activity.now.mockReset().mockResolvedValue(SNAPSHOT);
    schedules.setPaused.mockReset().mockResolvedValue({
      schedule: { id: 'x1', agent_id: 'a1', status: 'active' },
    });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async (snapshot?: NowSnapshot, path = '/activity') => {
    await act(async () => {
      root.render(
        <Provider store={makeStore(snapshot)}>
          <TooltipProvider>
            <MemoryRouter initialEntries={[path]}>
              <Now />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });
  };
  const button = (label: string) =>
    Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === label,
    ) as HTMLButtonElement;

  it('lists what needs the user, connections to reconnect included', async () => {
    await render();
    expect(container.textContent).toContain('activity.now.needsYou');
    expect(container.textContent).toContain('activity.now.approve');
    expect(container.textContent).toContain('activity.now.pausedAfter:3');
    expect(container.textContent).toContain(
      'activity.now.approve:send_email and http_request',
    );
    expect(container.textContent).toContain('activity.now.reconnect');
  });

  it.each([
    [{ status: 'pending' }, 'queued'],
    [{ status: 'processing', retrying: true }, 'saving'],
    [{ status: 'pending', retrying: true }, 'retrying'],
  ])('says where a memory update is: %o', async (fields, state) => {
    await render({
      ...SNAPSHOT,
      running: [
        {
          kind: 'memory',
          id: 'u1',
          title: 'Trip',
          conversation_id: 'c1',
          agent_name: 'Desk',
          started_at: new Date().toISOString(),
          ...fields,
        },
      ],
    });
    const row = container.querySelector('li[data-kind="memory"]')!;
    expect(row.textContent).toContain('Trip');
    expect(row.textContent).toContain(`activity.now.memory.${state}`);
  });

  it("asks a team's Admins to reconnect the team's broken account, and nobody else", async () => {
    const teamStore = (actions: string[]) => {
      const store = configureStore({
        reducer: {
          activity: activityReducer,
          preference: () => ({ token: 'tok' }),
          connectors: () => ({
            // The caller's own broken account waits for Personal.
            connections: [
              {
                id: 'k1',
                name: 'Slack',
                display_name: null,
                account_label: 'dana@example.com',
                status: 'reconnect_needed',
              },
            ],
            teams: {
              t1: {
                catalog: [],
                loaded: true,
                failed: false,
                latestRequestId: null,
                connections: [
                  {
                    id: 'drive',
                    connector_key: 'google_drive',
                    name: 'Google Drive',
                    display_name: null,
                    account_label: 'ops@example.com',
                    owner: 'team',
                    status: 'reconnect_needed',
                    allowed_actions: actions,
                    source_count: 3,
                    broken_since: new Date().toISOString(),
                  },
                ],
              },
            },
          }),
          workspace: () => ({ current: 't1' }),
          monitors: () => ({ order: [], byId: {}, loading: false }),
          schedules: (state = {}) => state,
        },
      });
      store.dispatch(loadActivityNow.fulfilled(SNAPSHOT, 'req'));
      return store;
    };
    const renderIn = async (store: ReturnType<typeof teamStore>) =>
      act(async () => {
        root.render(
          <Provider store={store}>
            <TooltipProvider>
              <MemoryRouter>
                <Now />
              </MemoryRouter>
            </TooltipProvider>
          </Provider>,
        );
      });
    signInAgain.reconnect.mockReset();
    await renderIn(teamStore(['view', 'sync', 'manage']));
    const rows = Array.from(container.querySelectorAll('li')).filter((li) =>
      li.textContent?.includes('activity.now.reconnect'),
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain('activity.now.teamConnection');
    expect(rows[0].textContent).toContain('activity.now.feedsSources:3');
    expect(rows[0].textContent).toContain('activity.now.since');
    expect(rows[0].textContent).not.toContain('dana@example.com');
    await act(async () => button('activity.now.reconnectAction').click());
    expect(signInAgain.reconnect).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'drive', owner: 'team' }),
    );
    // An Editor gets no row: only the owner and Admins can reconnect it.
    await renderIn(teamStore(['view', 'sync']));
    expect(container.textContent).not.toContain('activity.now.reconnect');
  });

  it('lists a chat waiting on its questions, counted with the rest', async () => {
    const question = {
      kind: 'question' as const,
      id: 'question:c3',
      conversation_id: 'c3',
      title: 'Halvorsen QBR',
      agent_name: 'Account desk',
      expires_at: new Date(Date.now() + 30 * 60_000).toISOString(),
    };
    await render({ ...SNAPSHOT, needs_you: [...SNAPSHOT.needs_you, question] });
    expect(container.textContent).toContain('activity.now.waitingForAnswer');
    expect(container.textContent).toContain('Halvorsen QBR');
    expect(container.textContent).toContain('activity.now.question');
    expect(button('activity.now.answer')).toBeDefined();
    // Three items and the connection to reconnect.
    const needsYou = Array.from(container.querySelectorAll('h2, h3'))
      .find((h) => h.textContent?.startsWith('activity.now.needsYou'))
      ?.querySelector('[data-slot="count"]')?.textContent;
    expect(needsYou).toContain('4');
  });

  it.each([
    ['approval', 'review', '2030-09-04T12:00:00Z', 'personal'],
    ['question', 'answer', '2030-09-01T12:30:00Z', 't1'],
  ] as const)(
    'keeps a chat %s and its marks until the server clears it',
    async (kind, action, expires_at, workspace) => {
      const created_at = '2030-09-01T12:00:00Z';
      const turn = {
        id: `${kind}:c3`,
        conversation_id: 'c3',
        title: 'Renewal details',
        created_at,
        expires_at,
      };
      const empty: NowSnapshot = {
        ...SNAPSHOT,
        running: [],
        needs_you: [],
        approval_conversations: [],
      };
      const store = configureStore({
        reducer: {
          activity: activityReducer,
          waiting: waitingReducer,
          preference: () => ({ token: 'tok' }),
          connectors: () => ({ connections: [] }),
          monitors: () => ({ order: [], byId: {}, loading: false }),
        },
        middleware: (defaults) =>
          defaults().prepend(activityListenerMiddleware.middleware),
      });
      store.dispatch(switchWorkspace(workspace));
      const router = createMemoryRouter([{ path: '*', element: <Now /> }], {
        initialEntries: ['/activity'],
      });
      const mark = () =>
        container.querySelector('[data-testid="conversation-mark"]');
      vi.useFakeTimers();
      vi.setSystemTime(new Date(created_at));
      try {
        requests.get.mockClear();
        activity.now
          .mockResolvedValueOnce({
            ...empty,
            needs_you: [
              kind === 'approval'
                ? { ...turn, kind, tools: ['mail'] }
                : { ...turn, kind },
            ],
            approval_conversations: ['c3'],
          })
          .mockResolvedValueOnce(empty);
        await act(async () => {
          await store.dispatch(loadActivityNow('poll'));
          root.render(
            <Provider store={store}>
              <TooltipProvider>
                <ActivityNavBadge />
                <ConversationMark conversationId="c3" />
                <RouterProvider router={router} />
              </TooltipProvider>
            </Provider>,
          );
        });
        const deadline = `activity.now.answerBy:${formatDeadline(expires_at, 'en')}`;
        expect(rowOf(turn.title).textContent).toContain(deadline);
        expect(container.textContent).toContain('activity.nav.needsYou:1');
        expect(mark()?.getAttribute('aria-label')).toBe(
          'activity.marks.needsYou',
        );
        await act(async () => button(`activity.now.${action}`).click());
        expect(router.state.location.pathname).toBe('/c/c3');
        expect(requests.get).not.toHaveBeenCalled();
        await act(async () => {
          store.dispatch(dismissWaiting([`${turn.id}@${created_at}`]));
          store.dispatch(markConversationRead.pending('read', 'c3'));
          await vi.advanceTimersByTimeAsync(60_000);
        });
        expect(rowOf(turn.title).textContent).toContain(deadline);
        expect(mark()).not.toBeNull();
        await act(async () => {
          store.dispatch(
            sseEventReceived({
              id: 'cleared',
              type: 'tool.approval.cleared',
              payload: { conversation_id: 'c3' },
            } as SSEEvent),
          );
          await vi.advanceTimersByTimeAsync(REFRESH_DEBOUNCE_MS + 1);
        });
        expect(container.textContent).not.toContain(turn.title);
        expect(container.textContent).not.toContain('activity.nav.needsYou');
        expect(mark()).toBeNull();
      } finally {
        router.dispose();
        vi.useRealTimers();
      }
    },
  );

  it('counts what runs as the sidebar does, a chat just started included', async () => {
    const store = makeStore();
    await act(async () => {
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MemoryRouter>
              <Now />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });
    const heading = (title: string) =>
      Array.from(container.querySelectorAll('h2, h3'))
        .find((h) => h.textContent?.startsWith(title))
        ?.querySelector('[data-slot="count"]')?.textContent;
    const stat = (label: string) =>
      Array.from(container.querySelectorAll('p')).find(
        (p) => p.textContent === label,
      )?.parentElement?.textContent;
    const rows = SNAPSHOT.running.length;
    // The card, the heading and the rows agree: an API row is one.
    expect(stat('activity.now.stats.running')).toContain(String(rows));
    expect(heading('activity.now.runningTitle')).toContain(String(rows));
    await act(async () => {
      store.dispatch(
        sseEventReceived({
          id: 'e',
          type: 'message.started',
          payload: { conversation_id: 'c9' },
        } as SSEEvent),
      );
    });
    expect(stat('activity.now.stats.running')).toContain(String(rows + 1));
  });

  it('links the failed tile to History only when something failed', async () => {
    const link = () =>
      Array.from(container.querySelectorAll('p'))
        .find((p) => p.textContent === 'activity.now.stats.failed')
        ?.parentElement?.querySelector('a');
    await render();
    expect(link()?.getAttribute('href')).toBe('/activity/history');
    expect(link()?.textContent).toBe('activity.now.stats.viewInHistory');
    await render({ ...SNAPSHOT, stats: { next_24h: 1, failed_24h: 0 } });
    expect(link()).toBeNull();
  });

  it('lists running work and what runs next', async () => {
    await render();
    expect(container.textContent).toContain('Nordhaven renewal prep');
    expect(container.textContent).toContain('Carrier handbook 2026.pdf');
    expect(container.textContent).toContain('Daily support digest');
  });

  it('shows the step a workflow run is on', async () => {
    await render();
    const row = (kind: string) =>
      container.querySelector(`li[data-kind="${kind}"]`) as HTMLElement;
    expect(row('webhook').textContent).toContain('activity.now.stepOf');
    expect(row('webhook').textContent).toContain('Draft renewal email');
    expect(row('webhook').querySelector('[role="progressbar"]')).not.toBeNull();
    // A branching workflow has no step count, so no bar.
    expect(row('workflow').textContent).toContain('activity.now.step');
    expect(row('workflow').textContent).toContain('Classify');
    expect(row('workflow').querySelector('[role="progressbar"]')).toBeNull();
  });

  it("sums up an agent's API requests in one row that opens its logs", async () => {
    await render();
    const row = container.querySelector('li[data-kind="api"]') as HTMLElement;
    expect(row.textContent).toContain('Support bot');
    expect(row.textContent).toContain('activity.now.apiRequests:3');
    expect(
      Array.from(row.querySelectorAll('button')).some(
        (b) => b.textContent === 'Support bot',
      ),
    ).toBe(true);
    // No Stop: the caller holds the request.
    expect(row.textContent).not.toContain('activity.now.stop');
  });

  it('says what an ingest is doing and how long it has run', async () => {
    // A pinned clock: the run time must not tick on while the test runs.
    const now = Date.parse('2026-11-15T12:00:00Z');
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(now);
    try {
      await render({
        ...SNAPSHOT,
        running: SNAPSHOT.running.map((item) =>
          item.id === 's2'
            ? { ...item, started_at: new Date(now - 95_000).toISOString() }
            : item,
        ),
      });
      const [embedding, reading] = Array.from(
        container.querySelectorAll('li[data-kind="ingest"]'),
      ) as HTMLElement[];
      expect(embedding.textContent).toContain('activity.now.operation.sync');
      expect(embedding.textContent).toContain('activity.now.chunks');
      expect(reading.textContent).toContain('activity.now.operation.upload');
      expect(reading.textContent).toContain('activity.now.reading');
      expect(reading.textContent).toContain('1:35');
      expect(reading.querySelector('[role="progressbar"]')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('lists a knowledge sync batch in Up next', async () => {
    await render();
    const row = Array.from(container.querySelectorAll('li')).find((li) =>
      li.textContent?.includes('activity.now.syncBatch.daily'),
    ) as HTMLElement;
    expect(row).toBeDefined();
    expect(row.textContent).toContain('activity.now.syncSources:2');
    expect(row.textContent).toContain('Carrier portal and Rate cards');
    expect(row.textContent).toContain('activity.now.syncBlocked:1');
    expect(row.querySelector('a')?.getAttribute('href')).toBe(
      '/settings/knowledge',
    );
  });

  const stopAnswer = async () => {
    const trigger = container.querySelector<HTMLButtonElement>(
      'li[data-kind="chat"] button[aria-haspopup="menu"]',
    )!;
    await act(async () =>
      trigger.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      ),
    );
    const stop = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).find((el) => el.textContent === 'activity.now.stop')!;
    await act(async () => stop.click());
  };
  it('opens the chat once from its title and stays on Now when using Stop', async () => {
    const router = createMemoryRouter([{ path: '*', element: <Now /> }], {
      initialEntries: ['/activity'],
    });
    const destinations: string[] = [];
    const unsubscribe = router.subscribe((state) =>
      destinations.push(state.location.pathname),
    );
    try {
      await act(async () =>
        root.render(
          <Provider store={makeStore()}>
            <TooltipProvider>
              <RouterProvider router={router} />
            </TooltipProvider>
          </Provider>,
        ),
      );
      await stopAnswer();
      expect(destinations).toEqual([]);
      await act(async () => button('Nordhaven renewal prep').click());
      expect(destinations).toEqual(['/c/c1']);
    } finally {
      unsubscribe();
      router.dispose();
    }
  });

  it('shows an alert when Stop fails and retires it on retry', async () => {
    await render();
    activity.stopMessage.mockRejectedValueOnce(new Error('refused'));
    await stopAnswer();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'activity.now.stopFailed',
    );
    await stopAnswer();
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(activity.stopMessage).toHaveBeenCalledTimes(2);
  });

  it('stops a running answer', async () => {
    await render();
    await stopAnswer();
    expect(activity.stopMessage).toHaveBeenCalledWith('m1', 'tok');
  });

  it('includes the schedule and failure count in the paused title button name', async () => {
    await render();
    const title = 'activity.now.pausedAfter:3:Prospect news scan';
    const paused = button(title);
    expect(paused.getAttribute('aria-label') ?? paused.textContent).toContain(
      title,
    );
  });

  it('resumes a schedule paused after failures', async () => {
    await render();
    await act(async () => button('agents.schedules.resume').click());
    expect(schedules.setPaused).toHaveBeenCalledWith('x1', 'resume', 'tok');
  });

  const REQUEST: RequestItem = {
    kind: 'request',
    id: 'request:q1',
    request_id: 'q1',
    request_kind: 'step',
    title: 'Approve refund over €500',
    trigger: 'app',
    source: {
      kind: 'workflow',
      name: 'Refund Desk',
      agent_id: 'a1',
      workflow_id: 'w1',
    },
    starter: { user_id: 'julia', label: 'julia@meridian.test' },
    agent_id: 'a1',
    agent_name: 'Refund Desk',
    deadline: new Date(Date.now() + 3 * 86_400_000).toISOString(),
  };
  const DETAIL = {
    id: 'q1',
    kind: 'step',
    status: 'open',
    title: 'Approve refund over €500',
    message: 'Refund €640.00 to Halvorsen Logistics.',
    answers: [
      { label: 'Approve', sourceHandle: 'approve' },
      { label: 'Reject', sourceHandle: 'reject' },
    ],
    fields: [],
    details: {},
    workspace: { id: 't1', name: 'Customer Support' },
    source: REQUEST.source,
    asked: [{ user_id: 'dana', label: 'dana@meridian.test' }],
    starter: REQUEST.starter,
    trigger: 'app',
    deadline: REQUEST.deadline,
    created_at: new Date().toISOString(),
    closed_at: null,
    answer: null,
    answered_by: null,
    answered_at: null,
    comment: null,
    field_values: null,
    you: {
      asked: true,
      is_starter: false,
      can_answer: true,
      can_cancel: false,
    },
  };
  const rowOf = (text: string) =>
    Array.from(container.querySelectorAll('li')).find((li) =>
      li.textContent?.includes(text),
    ) as HTMLElement;
  const sheet = () =>
    document.querySelector<HTMLElement>('[data-slot="sheet-content"]');

  it('lists a request first, drawn like an approval, and opens it in the panel', async () => {
    requests.get.mockReset().mockResolvedValue(DETAIL);
    await render({
      ...SNAPSHOT,
      needs_you: [
        REQUEST,
        {
          ...REQUEST,
          id: 'request:q2',
          request_id: 'q2',
          request_kind: 'tool',
          title: 'Approve Gmail · send_message',
          trigger: 'schedule',
          source: {
            ...REQUEST.source,
            kind: 'agent',
            name: 'Vendor Due Diligence',
          },
          starter: { user_id: 'lena', label: 'lena@meridian.test' },
        },
        ...SNAPSHOT.needs_you,
      ],
    });
    const items = Array.from(container.querySelectorAll('section li')).map(
      (li) => li.textContent ?? '',
    );
    expect(items[0]).toContain('Approve refund over €500');
    expect(items[1]).toContain('Approve Gmail · send_message');
    const step = rowOf('Approve refund over €500');
    expect(step.textContent).toContain('activity.kind.workflow');
    expect(step.textContent).toContain('Refund Desk');
    expect(step.textContent).toContain(
      'personRequests.startedBy:julia@meridian.test',
    );
    expect(step.textContent).toContain(
      `personRequests.answerBy:${formatDeadline(REQUEST.deadline, 'en')}`,
    );
    expect(step.textContent).toContain('personRequests.request');
    const scheduled = rowOf('Approve Gmail · send_message');
    expect(scheduled.textContent).toContain('activity.kind.schedule');
    expect(scheduled.textContent).toContain(
      'personRequests.setBy:lena@meridian.test',
    );
    // Counted with the rest: two requests, two items and the reconnect.
    const needsYou = Array.from(container.querySelectorAll('h2, h3'))
      .find((h) => h.textContent?.startsWith('activity.now.needsYou'))
      ?.querySelector('[data-slot="count"]')?.textContent;
    expect(needsYou).toContain('5');

    const review = Array.from(step.querySelectorAll('button')).find(
      (b) => b.textContent === 'activity.now.review',
    ) as HTMLButtonElement;
    await act(async () => review.click());
    expect(requests.get).toHaveBeenCalledWith('q1', 'tok');
    expect(sheet()?.textContent).toContain('Refund €640.00 to Halvorsen');
    // The row whose panel is open is selected.
    expect(rowOf('Approve refund over €500').getAttribute('aria-current')).toBe(
      'true',
    );
  });

  it('opens the request a link names, even before the snapshot is in', async () => {
    requests.get.mockReset().mockResolvedValue(DETAIL);
    activity.now.mockReset().mockReturnValue(new Promise(() => undefined));
    await act(async () => {
      const store = configureStore({
        reducer: {
          activity: activityReducer,
          preference: () => ({ token: 'tok' }),
          connectors: () => ({ connections: [] }),
          monitors: () => ({ order: [], byId: {}, loading: false }),
        },
      });
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MemoryRouter initialEntries={['/activity?request=q1']}>
              <Now />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });
    expect(requests.get).toHaveBeenCalledWith('q1', 'tok');
    expect(sheet()?.textContent).toContain('Approve refund over €500');
  });

  it("marks a run that waits for someone's answer, counted on the card", async () => {
    const waiting = {
      kind: 'workflow' as const,
      id: 'r7',
      run_id: 'r7',
      status: 'waiting',
      title: 'Refund Desk',
      agent_id: 'a1',
      started_at: new Date().toISOString(),
      waiting_for: {
        request_id: 'q7',
        request_kind: 'step' as const,
        title: 'Approve refund over €500',
        mode: 'people' as const,
        role: null,
        asked: [{ user_id: 'lena', label: 'lena@meridian.test' }],
        count: 1,
        deadline: REQUEST.deadline,
        you_can_answer: false,
      },
    };
    await render({
      ...SNAPSHOT,
      running: [waiting, ...SNAPSHOT.running],
      stats: { ...SNAPSHOT.stats, waiting_runs: 1 },
    });
    const row = container.querySelector(
      'li[data-kind="workflow"]',
    ) as HTMLElement;
    expect(row.textContent).toContain(
      'personRequests.waitingFor:lena@meridian.test',
    );
    expect(row.textContent).not.toContain('activity.now.running');
    expect(row.querySelector('[data-status-level="progress"]')).not.toBeNull();
    // Not theirs to answer: no Review.
    expect(row.textContent).not.toContain('activity.now.review');
    const stat = (label: string) =>
      Array.from(container.querySelectorAll('p')).find(
        (p) => p.textContent === label,
      )?.parentElement?.textContent;
    // The card counts every row listed, and says how many wait.
    expect(stat('activity.now.stats.running')).toContain(
      String(SNAPSHOT.running.length + 1),
    );
    expect(stat('activity.now.stats.running')).toContain(
      'activity.now.stats.waiting:1',
    );

    // One the caller may answer points them at it.
    requests.get.mockReset().mockResolvedValue({ ...DETAIL, id: 'q7' });
    await render({
      ...SNAPSHOT,
      running: [
        {
          ...waiting,
          waiting_for: {
            ...waiting.waiting_for,
            mode: 'roles' as const,
            role: 'admin' as const,
            count: 3,
            you_can_answer: true,
          },
        },
      ],
      stats: { ...SNAPSHOT.stats, waiting_runs: 1 },
    });
    const mine = container.querySelector(
      'li[data-kind="workflow"]',
    ) as HTMLElement;
    expect(
      mine.querySelector('[data-status-level="warning"]')?.textContent,
    ).toBe('activity.now.waitingForAnswer');
    const review = Array.from(mine.querySelectorAll('button')).find(
      (b) => b.textContent === 'activity.now.review',
    ) as HTMLButtonElement;
    await act(async () => review.click());
    expect(requests.get).toHaveBeenCalledWith('q7', 'tok');
  });

  it('opens the request of a run waiting for someone else, where its starter can cancel it', async () => {
    const waitingFor = {
      title: 'Approve refund over €500',
      mode: 'roles' as const,
      role: 'admin' as const,
      asked: [{ user_id: 'dana', label: 'dana@meridian.test' }],
      count: 1,
      deadline: REQUEST.deadline,
      you_can_answer: false,
    };
    const starterView = {
      ...DETAIL,
      you: {
        asked: false,
        is_starter: true,
        can_answer: false,
        can_cancel: true,
      },
    };
    const cases = [
      {
        row: {
          kind: 'workflow' as const,
          id: 'r9',
          run_id: 'r9',
          status: 'waiting',
          title: 'Refund Desk',
          agent_id: 'a1',
          started_at: new Date().toISOString(),
          waiting_for: {
            ...waitingFor,
            request_id: 'q9',
            request_kind: 'step' as const,
          },
        },
        detail: { ...starterView, id: 'q9' },
      },
      // A scheduled run waiting for a tool approval, listed for whoever set the schedule.
      {
        row: {
          kind: 'schedule' as const,
          id: 'sr1',
          run_id: 'sr1',
          schedule_id: 's1',
          status: 'waiting',
          title: 'Vendor Due Diligence',
          agent_id: 'a2',
          started_at: new Date().toISOString(),
          waiting_for: {
            ...waitingFor,
            request_id: 'q10',
            request_kind: 'tool' as const,
            title: 'Approve Gmail · send_message',
          },
        },
        detail: {
          ...starterView,
          id: 'q10',
          kind: 'tool',
          title: 'Approve Gmail · send_message',
          answers: [
            { label: 'Approve', sourceHandle: 'approve' },
            { label: 'Deny', sourceHandle: 'deny' },
          ],
          details: { tool: 'Gmail', action: 'send_message', arguments: {} },
          trigger: 'schedule',
        },
      },
    ];
    for (const { row: item, detail } of cases) {
      requests.get.mockReset().mockResolvedValue(detail);
      await render({
        ...SNAPSHOT,
        running: [item],
        stats: { ...SNAPSHOT.stats, waiting_runs: 1 },
      });
      const row = container.querySelector(
        `li[data-kind="${item.kind}"]`,
      ) as HTMLElement;
      // Not theirs to answer: no Review, but a quiet way to the request.
      expect(row.textContent).not.toContain('activity.now.review');
      const view = Array.from(row.querySelectorAll('button')).find(
        (b) => b.textContent === 'activity.now.viewRequest',
      ) as HTMLButtonElement;
      expect(view).toBeDefined();
      await act(async () => view.click());
      expect(requests.get).toHaveBeenCalledWith(
        item.waiting_for.request_id,
        'tok',
      );
      const panel = sheet()?.textContent ?? '';
      expect(panel).toContain('personRequests.asked');
      expect(panel).toContain('personRequests.waitingUntil');
      expect(
        Array.from(sheet()?.querySelectorAll('button') ?? []).some(
          (b) => b.textContent === 'personRequests.cancel',
        ),
      ).toBe(true);
      await act(async () => root.render(<></>));
    }
  });

  it('keeps a run answered but not yet resumed waiting, with no target to name', async () => {
    await render({
      ...SNAPSHOT,
      running: [
        {
          kind: 'workflow' as const,
          id: 'r12',
          run_id: 'r12',
          status: 'waiting',
          title: 'Refund Desk',
          agent_id: 'a1',
          progress: 0.5,
          started_at: new Date(Date.now() - 90_000).toISOString(),
          waiting_for: null,
        },
      ],
      stats: { ...SNAPSHOT.stats, waiting_runs: 1 },
    });
    const row = container.querySelector(
      'li[data-kind="workflow"]',
    ) as HTMLElement;
    expect(row.textContent).toContain('Refund Desk');
    // Neither bar nor stopwatch, and no Running badge: it waits.
    expect(row.querySelector('[role="progressbar"]')).toBeNull();
    expect(row.querySelector('.tabular-nums')).toBeNull();
    expect(row.textContent).not.toContain('activity.now.running');
    expect(row.querySelector('[data-status-level="progress"]')).not.toBeNull();
    expect(row.textContent).toContain('activity.history.status.waiting');
    expect(row.textContent).not.toContain('personRequests.waitingFor');
    // No request to open.
    const labels = Array.from(row.querySelectorAll('button')).map(
      (b) => b.textContent,
    );
    expect(labels).not.toContain('activity.now.review');
    expect(labels).not.toContain('activity.now.viewRequest');
  });

  it("lists a team's waiting webhook run for an Admin who may not open its request", async () => {
    await render({
      ...SNAPSHOT,
      running: [
        {
          kind: 'workflow' as const,
          id: 'r11',
          run_id: 'r11',
          status: 'waiting',
          title: 'Refund Desk',
          agent_id: 'a1',
          started_at: new Date().toISOString(),
          waiting_for: {
            request_id: 'q11',
            request_kind: 'step' as const,
            title: 'Approve refund over €500',
            mode: 'people' as const,
            role: null,
            asked: [{ user_id: 'julia', label: 'julia@meridian.test' }],
            count: 1,
            deadline: REQUEST.deadline,
            you_can_answer: false,
            you_can_view: false,
          },
        },
      ],
      stats: { ...SNAPSHOT.stats, waiting_runs: 1 },
    });
    const row = container.querySelector(
      'li[data-kind="workflow"]',
    ) as HTMLElement;
    expect(row.textContent).toContain('Refund Desk');
    expect(row.textContent).toContain(
      'personRequests.waitingFor:julia@meridian.test',
    );
    const labels = Array.from(row.querySelectorAll('button')).map(
      (b) => b.textContent,
    );
    // Neither asked nor its starter: the request isn't theirs to open, the agent's logs are.
    expect(labels).not.toContain('activity.now.review');
    expect(labels).not.toContain('activity.now.viewRequest');
    expect(labels).toContain('Refund Desk');
  });

  it('gives a run the caller may answer only its Review', async () => {
    await render({
      ...SNAPSHOT,
      running: [
        {
          kind: 'workflow' as const,
          id: 'r9',
          run_id: 'r9',
          status: 'waiting',
          title: 'Refund Desk',
          agent_id: 'a1',
          started_at: new Date().toISOString(),
          waiting_for: {
            request_id: 'q9',
            request_kind: 'step' as const,
            title: 'Approve refund over €500',
            mode: 'roles' as const,
            role: 'admin' as const,
            asked: [],
            count: 3,
            deadline: REQUEST.deadline,
            you_can_answer: true,
          },
        },
      ],
      stats: { ...SNAPSHOT.stats, waiting_runs: 1 },
    });
    const row = container.querySelector(
      'li[data-kind="workflow"]',
    ) as HTMLElement;
    expect(row.textContent).toContain('activity.now.review');
    expect(row.textContent).not.toContain('activity.now.viewRequest');
  });

  it('keeps no stopwatch or progress on a run that waits', async () => {
    const now = Date.parse('2026-11-15T12:00:00Z');
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(now);
    const interval = vi.spyOn(window, 'setInterval');
    try {
      await render({
        ...SNAPSHOT,
        running: [
          {
            kind: 'workflow' as const,
            id: 'r8',
            run_id: 'r8',
            status: 'waiting',
            title: 'Refund Desk',
            agent_id: 'a1',
            started_at: new Date(now - 95_000).toISOString(),
            workflow_progress: {
              done: 1,
              total: 3,
              current: { node_id: 'ask', title: 'Approve', type: 'ask_person' },
            },
            waiting_for: {
              request_id: 'q8',
              request_kind: 'step' as const,
              title: 'Approve refund',
              mode: 'starter' as const,
              role: null,
              asked: [],
              count: 1,
              deadline: REQUEST.deadline,
              you_can_answer: false,
            },
          },
        ],
      });
      const row = container.querySelector(
        'li[data-kind="workflow"]',
      ) as HTMLElement;
      expect(row.textContent).not.toContain('1:35');
      expect(row.querySelector('[role="progressbar"]')).toBeNull();
      // Nothing under Running moves each second, so Now doesn't re-render
      // every second.
      expect(interval.mock.calls.some(([, every]) => every === 1000)).toBe(
        false,
      );
    } finally {
      interval.mockRestore();
      vi.useRealTimers();
    }
  });

  it('says on the Needs you card which item runs out first, of any kind', async () => {
    const sub = () =>
      Array.from(container.querySelectorAll('p')).find(
        (p) => p.textContent === 'activity.now.stats.needsYou',
      )?.parentElement?.textContent;
    await render({
      ...SNAPSHOT,
      needs_you: [REQUEST, ...SNAPSHOT.needs_you],
      stats: {
        ...SNAPSHOT.stats,
        soonest_deadline: {
          kind: 'request',
          id: REQUEST.id,
          at: new Date(Date.now() + 24 * 60_000).toISOString(),
        },
      },
    });
    expect(sub()).toContain('activity.now.stats.requestExpires');
    await render({
      ...SNAPSHOT,
      stats: {
        ...SNAPSHOT.stats,
        soonest_deadline: {
          kind: 'question',
          id: 'question:c3',
          at: new Date(Date.now() + 24 * 60_000).toISOString(),
        },
      },
    });
    expect(sub()).toContain('activity.now.stats.questionExpires');
    // An older server sends none: the first approval's.
    await render();
    expect(sub()).toContain('activity.now.stats.approvalExpires');
  });

  it('filters the running list by kind', async () => {
    await render();
    const knowledge = Array.from(
      container.querySelectorAll('[role="radio"]'),
    ).find(
      (b) => b.textContent === 'activity.now.filters.knowledge',
    ) as HTMLElement;
    await act(async () => knowledge.click());
    const kinds = Array.from(container.querySelectorAll('li[data-kind]')).map(
      (li) => li.getAttribute('data-kind'),
    );
    expect(kinds).toEqual(['ingest', 'ingest']);
  });
});
