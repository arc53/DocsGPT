import { configureStore } from '@reduxjs/toolkit';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api/services/activityService', () => ({
  default: { waitingForYou: vi.fn() },
}));

import activityService from '../api/services/activityService';
import workspaceReducer, {
  loadWorkspaces,
  PERSONAL_ROW,
  type WorkspaceRow,
} from '../workspace/workspaceSlice';
import { sseEventReceived, type SSEEvent } from './notificationsSlice';
import reducer, {
  changesWaiting,
  dismissKey,
  dismissWaiting,
  loadWaiting,
  resetWaiting,
  selectDismissedWaiting,
  WAITING_REFRESH_MS,
  waitingListenerMiddleware,
} from './waitingSlice';
import type {
  NeedsYouCounts,
  WaitingItem,
  WaitingList,
  WaitingRequest,
  WaitingTurn,
} from './waitingTypes';

const SUPPORT = { id: 't1', name: 'Customer Support' };
const PERSONAL = { id: null, name: 'Personal' };

const request = (id: string, extra: Partial<WaitingRequest> = {}) =>
  ({
    kind: 'request',
    id: `request:${id}`,
    request_id: id,
    request_kind: 'step',
    title: 'Approve refund over €500',
    trigger: 'app',
    workspace: SUPPORT,
    source: {
      kind: 'workflow',
      name: 'Refund Desk',
      agent_id: 'a1',
      workflow_id: 'w1',
    },
    conversation_id: null,
    created_at: '2026-11-29T10:00:00+00:00',
    deadline: '2099-12-02T10:00:00+00:00',
    ...extra,
  }) as WaitingRequest;

const turn = (
  kind: 'approval' | 'question',
  chat: string,
  extra: Partial<WaitingTurn> = {},
): WaitingTurn => ({
  kind,
  id: `${kind}:${chat}`,
  conversation_id: chat,
  conversation_name: 'Q4 carrier rates',
  workspace: PERSONAL,
  created_at: '2026-11-29T10:05:00+00:00',
  expires_at: '2099-11-29T10:35:00+00:00',
  ...(kind === 'approval' ? { tools: ['gmail'] } : {}),
  ...extra,
});

const created = (
  id: string,
  extra: Record<string, unknown> = {},
): SSEEvent => ({
  id: `e-${id}`,
  type: 'request.created',
  ts: new Date().toISOString(),
  scope: { kind: 'person_request', id },
  payload: {
    request_id: id,
    kind: 'step',
    title: 'Approve refund over €500',
    status: 'open',
    deadline: '2099-12-02T10:00:00+00:00',
    created_at: '2026-11-29T10:00:00+00:00',
    closed_at: null,
    workspace: SUPPORT,
    source: {
      kind: 'workflow',
      name: 'Refund Desk',
      agent_id: 'a1',
      workflow_id: 'w1',
    },
    starter: { user_id: 'julia', label: 'julia@meridian.test' },
    trigger: 'app',
    answered_by: null,
    answer: null,
    url: `/activity?request=${id}`,
    you_are_asked: true,
    ...extra,
  },
});

const settled = (type: string, id: string): SSEEvent => ({
  id: `s-${type}-${id}`,
  type,
  ts: new Date().toISOString(),
  payload: { request_id: id, you_are_asked: true },
});

const cleared = (chat: string): SSEEvent => ({
  id: `c-${chat}`,
  type: 'tool.approval.cleared',
  scope: { kind: 'conversation', id: chat },
  payload: { conversation_id: chat, reason: 'decided' },
});

const makeStore = () =>
  configureStore({
    reducer: {
      waiting: reducer,
      preference: () => ({ token: 'tok' as string | null }),
    },
    middleware: (getDefault) =>
      getDefault().prepend(waitingListenerMiddleware.middleware),
  });

const ids = (store: ReturnType<typeof makeStore>) =>
  store.getState().waiting.items.map((item) => item.id);

const NO_COUNTS: NeedsYouCounts = { workspaces: {}, total: 0 };

const listed = (...items: WaitingItem[]) => ({ items, counts: NO_COUNTS });

beforeEach(() => {
  localStorage.clear();
  vi.useFakeTimers();
  vi.mocked(activityService.waitingForYou).mockReset();
  vi.mocked(activityService.waitingForYou).mockResolvedValue(listed());
});

afterEach(() => {
  vi.useRealTimers();
});

describe('waitingSlice: the first load', () => {
  it('lists what the server says waits, so a reload shows the rows again', async () => {
    vi.mocked(activityService.waitingForYou).mockResolvedValue(
      listed(request('r1'), turn('approval', 'c1'), turn('question', 'c2')),
    );
    const store = makeStore();
    await store.dispatch(loadWaiting());
    expect(ids(store)).toEqual(['request:r1', 'approval:c1', 'question:c2']);
    expect(store.getState().waiting.loaded).toBe(true);
    expect(activityService.waitingForYou).toHaveBeenCalledWith('tok');
  });

  it('keeps the counts of every workspace from the same answer', async () => {
    const counts = {
      workspaces: { t1: { requests: 2, turns: 0, total: 2 } },
      total: 2,
    };
    vi.mocked(activityService.waitingForYou).mockResolvedValue({
      items: [request('r1')],
      counts,
    });
    const store = makeStore();
    await store.dispatch(loadWaiting());
    expect(store.getState().waiting.counts).toEqual(counts);
    expect(activityService.waitingForYou).toHaveBeenCalledTimes(1);
  });

  it('a list asked for before another keeps neither its rows nor its counts', async () => {
    const stale = {
      workspaces: { t1: { requests: 1, turns: 0, total: 1 } },
      total: 1,
    };
    let answerFirst: (value: WaitingList) => void = () => {};
    vi.mocked(activityService.waitingForYou)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerFirst = resolve;
        }),
      )
      .mockResolvedValueOnce(listed());
    const store = makeStore();
    const first = store.dispatch(loadWaiting());
    await store.dispatch(loadWaiting());
    answerFirst({ items: [request('r1')], counts: stale });
    await first;
    expect(ids(store)).toEqual([]);
    expect(store.getState().waiting.counts).toEqual(NO_COUNTS);
  });
});

describe('waitingSlice: events', () => {
  it('adds a request the person is asked at once', () => {
    const store = makeStore();
    store.dispatch(sseEventReceived(created('r1')));
    const [row] = store.getState().waiting.items;
    expect(row).toMatchObject({
      kind: 'request',
      id: 'request:r1',
      request_id: 'r1',
      title: 'Approve refund over €500',
      workspace: SUPPORT,
    });
  });

  it('not one they only started, nor one replayed from the backlog', () => {
    const store = makeStore();
    store.dispatch(sseEventReceived(created('r1', { you_are_asked: false })));
    store.dispatch(
      sseEventReceived({
        ...created('r2'),
        ts: new Date(Date.now() - 10 * 60_000).toISOString(),
      }),
    );
    expect(ids(store)).toEqual([]);
  });

  it.each(['request.answered', 'request.expired', 'request.cancelled'])(
    'drops a request once %s',
    async (type) => {
      vi.mocked(activityService.waitingForYou).mockResolvedValue(
        listed(request('r1'), request('r2')),
      );
      const store = makeStore();
      await store.dispatch(loadWaiting());
      store.dispatch(sseEventReceived(settled(type, 'r1')));
      expect(ids(store)).toEqual(['request:r2']);
    },
  );

  it("drops a chat's approval or question once its pause is over", async () => {
    vi.mocked(activityService.waitingForYou).mockResolvedValue(
      listed(turn('approval', 'c1'), turn('question', 'c2')),
    );
    const store = makeStore();
    await store.dispatch(loadWaiting());
    store.dispatch(sseEventReceived(cleared('c1')));
    store.dispatch(sseEventReceived(cleared('c2')));
    expect(ids(store)).toEqual([]);
  });

  it('a list asked for before a change keeps the change', async () => {
    const store = makeStore();
    let answer: (value: WaitingList) => void = () => {};
    vi.mocked(activityService.waitingForYou).mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const loading = store.dispatch(loadWaiting());
    // While it is out: r1 is answered, r3 is made.
    store.dispatch(sseEventReceived(settled('request.answered', 'r1')));
    store.dispatch(sseEventReceived(created('r3')));
    answer(listed(request('r1'), request('r2')));
    await loading;
    expect(ids(store).sort()).toEqual(['request:r2', 'request:r3']);
  });

  it('a request settled before its created event arrives stays out', async () => {
    const store = makeStore();
    let answer: (value: WaitingList) => void = () => {};
    vi.mocked(activityService.waitingForYou).mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const loading = store.dispatch(loadWaiting());
    store.dispatch(sseEventReceived(settled('request.answered', 'r1')));
    // A late copy of its creation (a reconnect delivers out of order).
    store.dispatch(sseEventReceived(created('r1')));
    expect(ids(store)).toEqual([]);
    answer(listed(request('r1')));
    await loading;
    expect(ids(store)).toEqual([]);
  });

  it('refetches the rows and the counts, in one request, once after a burst', async () => {
    const store = makeStore();
    store.dispatch(sseEventReceived(created('r1')));
    store.dispatch(
      sseEventReceived({
        id: 'q',
        type: 'notification.created',
        payload: { kind: 'question', conversation_id: 'c2' },
      }),
    );
    store.dispatch(
      sseEventReceived({
        id: 'a',
        type: 'tool.approval.required',
        scope: { kind: 'conversation', id: 'c1' },
      }),
    );
    expect(activityService.waitingForYou).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(WAITING_REFRESH_MS + 10);
    expect(activityService.waitingForYou).toHaveBeenCalledTimes(1);
  });

  it('ignores what changes nothing that waits', async () => {
    const store = makeStore();
    store.dispatch(
      sseEventReceived({ id: 'j', type: 'job.updated', payload: {} }),
    );
    store.dispatch(
      sseEventReceived({
        id: 'n',
        type: 'notification.created',
        payload: { kind: 'job' },
      }),
    );
    await vi.advanceTimersByTimeAsync(WAITING_REFRESH_MS + 10);
    expect(activityService.waitingForYou).not.toHaveBeenCalled();
  });
});

describe('changesWaiting', () => {
  it('is the request, pause and notice events', () => {
    expect(changesWaiting(created('r1'))).toBe(true);
    expect(changesWaiting(settled('request.expired', 'r1'))).toBe(true);
    expect(changesWaiting(cleared('c1'))).toBe(true);
    expect(changesWaiting({ type: 'backlog.truncated' })).toBe(true);
    expect(
      changesWaiting({
        type: 'notification.created',
        payload: { kind: 'request' },
      }),
    ).toBe(true);
    expect(changesWaiting(created('r1', { you_are_asked: false }))).toBe(false);
  });
});

describe('waitingSlice: dismissals', () => {
  it('keeps a closed row closed across a reload, and a new pause of the chat shows', () => {
    const store = makeStore();
    const first = turn('approval', 'c1');
    store.dispatch(dismissWaiting([dismissKey(first)]));
    // A reload reads what was closed back.
    const reloaded = makeStore();
    const closed = selectDismissedWaiting(reloaded.getState());
    expect(closed.has(dismissKey(first))).toBe(true);
    const again = turn('approval', 'c1', {
      created_at: '2026-11-29T11:00:00+00:00',
    });
    expect(closed.has(dismissKey(again))).toBe(false);
  });

  it('lets a closure lapse a day after it was made', () => {
    const store = makeStore();
    const row = turn('approval', 'c1');
    store.dispatch(dismissWaiting([dismissKey(row)]));
    const lapses = selectDismissedWaiting(store.getState()).get(
      dismissKey(row),
    );
    expect(lapses).toBe(Date.now() + 24 * 60 * 60 * 1000);
  });

  it('another account starts empty but keeps what was closed', async () => {
    vi.mocked(activityService.waitingForYou).mockResolvedValue(
      listed(request('r1')),
    );
    const store = makeStore();
    await store.dispatch(loadWaiting());
    store.dispatch(dismissWaiting(['x@']));
    store.dispatch(resetWaiting());
    expect(ids(store)).toEqual([]);
    expect(store.getState().waiting.loaded).toBe(false);
    expect(store.getState().waiting.dismissed.map((d) => d.id)).toEqual(['x@']);
  });
});

describe('waitingSlice: workspace changes', () => {
  const team = (id: string, role: WorkspaceRow['role']): WorkspaceRow => ({
    id,
    kind: 'team',
    name: id,
    role,
  });

  const makeWorkspaceStore = () =>
    configureStore({
      reducer: {
        waiting: reducer,
        workspace: workspaceReducer,
        preference: () => ({ token: 'tok' as string | null }),
      },
      middleware: (getDefault) =>
        getDefault().prepend(waitingListenerMiddleware.middleware),
    });

  const workspacesLoaded = (
    store: ReturnType<typeof makeWorkspaceStore>,
    rows: WorkspaceRow[],
  ) => {
    const requestId = `w-${Math.random()}`;
    store.dispatch(loadWorkspaces.pending(requestId, { token: 'tok' }));
    store.dispatch(
      loadWorkspaces.fulfilled([PERSONAL_ROW, ...rows], requestId, {
        token: 'tok',
      }),
    );
  };

  it('drops the rows of a team the person left at once, then refetches', async () => {
    vi.mocked(activityService.waitingForYou).mockResolvedValue(
      listed(request('r1'), request('r2', { workspace: PERSONAL })),
    );
    const store = makeWorkspaceStore();
    await store.dispatch(loadWaiting());
    workspacesLoaded(store, [team('t1', 'admin')]);
    await vi.advanceTimersByTimeAsync(10);
    expect(activityService.waitingForYou).toHaveBeenCalledTimes(1);

    vi.mocked(activityService.waitingForYou).mockResolvedValue(
      listed(request('r2', { workspace: PERSONAL })),
    );
    workspacesLoaded(store, []);
    expect(ids(store as never)).toEqual(['request:r2']);
    await vi.advanceTimersByTimeAsync(10);
    expect(activityService.waitingForYou).toHaveBeenCalledTimes(2);
  });

  it('refetches when the role in a team changes', async () => {
    const store = makeWorkspaceStore();
    workspacesLoaded(store, [team('t1', 'admin')]);
    workspacesLoaded(store, [team('t1', 'editor')]);
    await vi.advanceTimersByTimeAsync(10);
    expect(activityService.waitingForYou).toHaveBeenCalledTimes(1);
  });

  it('refetches nothing when the list is unchanged', async () => {
    const store = makeWorkspaceStore();
    workspacesLoaded(store, [team('t1', 'admin')]);
    workspacesLoaded(store, [team('t1', 'admin')]);
    await vi.advanceTimersByTimeAsync(10);
    expect(activityService.waitingForYou).not.toHaveBeenCalled();
  });
});
