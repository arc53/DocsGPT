import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const store = vi.hoisted(() => ({
  preference: { token: 't' },
  notifications: undefined as
    | {
        health?: 'connecting' | 'healthy' | 'unhealthy';
        insightsVersion?: number;
        insightsVersionsByAgent?: Record<string, number>;
      }
    | undefined,
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => selector(store),
}));
const getConversationInsights = vi.hoisted(() => vi.fn());
vi.mock('../../api/services/userService', () => ({
  default: { getConversationInsights },
}));

import type { ConversationInsights } from '../types';
import {
  INSIGHTS_REFRESH_MS,
  useConversationInsights,
} from './useConversationInsights';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

/** A response whose window has `labelled` of `turns` answers labelled. */
const body = (labelled: number, unlabelled: number) =>
  ({
    success: true,
    available: true,
    enabled: true,
    coverage: {
      turns: labelled + unlabelled,
      labelled_turns: labelled,
      unlabelled_recent_turns: unlabelled,
    },
  }) as unknown as ConversationInsights;

const respond = (payload: unknown, ok = true) =>
  Promise.resolve({ ok, json: () => Promise.resolve(payload) });

// The sweep labels a window's answers every few minutes: while it is still
// at it the page asks again on its own, quietly, so the progress bar and
// the partial figures move without a reload.
describe('useConversationInsights refresh while labelling', () => {
  let container: HTMLDivElement;
  let root: Root;
  let seen: ReturnType<typeof useConversationInsights>;
  const statuses: string[] = [];
  let hidden = false;

  function Probe({ agentId = 'agent-1' }: { agentId?: string }) {
    seen = useConversationInsights(agentId, 'last_30_days');
    statuses.push(seen.status);
    return null;
  }

  const flush = () => act(async () => undefined);
  const tick = (ms = INSIGHTS_REFRESH_MS) =>
    act(async () => {
      vi.advanceTimersByTime(ms);
    });

  beforeEach(() => {
    vi.useFakeTimers();
    getConversationInsights.mockReset();
    statuses.length = 0;
    store.notifications = undefined;
    hidden = false;
    Object.defineProperty(document, 'hidden', {
      configurable: true,
      get: () => hidden,
    });
    container = document.createElement('div');
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    vi.useRealTimers();
    Reflect.deleteProperty(document, 'hidden');
  });

  const mount = async () => {
    act(() => root.render(createElement(Probe)));
    await flush();
  };

  it('asks again each period while analyzing, without going back to loading', async () => {
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(respond(body(8, 34)));
    await mount();
    expect(seen.data?.coverage.labelled_turns).toBe(2);
    statuses.length = 0;

    await tick(INSIGHTS_REFRESH_MS - 1);
    expect(getConversationInsights).toHaveBeenCalledTimes(1);
    await tick(1);
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
    expect(seen.status).toBe('ready');
    expect(seen.data?.coverage.labelled_turns).toBe(8);
    expect(statuses).not.toContain('loading');
  });

  it('keeps asking while partial, and stops once the window is labelled', async () => {
    getConversationInsights
      .mockReturnValueOnce(respond(body(30, 5)))
      .mockReturnValueOnce(respond(body(35, 0)));
    await mount();
    await tick();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
    expect(seen.data?.coverage.unlabelled_recent_turns).toBe(0);
    await tick();
    await tick();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
  });

  it('never polls a window that is already labelled', async () => {
    getConversationInsights.mockReturnValue(respond(body(30, 0)));
    await mount();
    await tick();
    expect(getConversationInsights).toHaveBeenCalledTimes(1);
  });

  it('ignores a promotion callback from a previous agent', async () => {
    getConversationInsights
      .mockReturnValueOnce(respond(body(30, 0)))
      .mockReturnValueOnce(respond(body(42, 0)))
      .mockReturnValueOnce(respond(body(31, 0)));
    await mount();
    const staleRefresh = seen.refresh;
    await act(async () =>
      root.render(createElement(Probe, { agentId: 'agent-2' })),
    );
    await act(async () => staleRefresh());
    expect(seen.data?.coverage.labelled_turns).toBe(42);
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
  });

  it('drops the figures if a refresh says access has been revoked', async () => {
    getConversationInsights
      .mockReturnValueOnce(respond(body(30, 0)))
      .mockResolvedValueOnce({ ok: false, status: 403 });
    await mount();
    await act(async () => seen.refresh());
    expect(seen.status).toBe('error');
    expect(seen.data).toBeNull();
  });

  it('keeps the figures when a background refresh fails', async () => {
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(respond({}, false))
      .mockReturnValueOnce(respond({ success: false }))
      .mockReturnValueOnce(respond(body(9, 33)));
    await mount();
    await tick();
    expect(seen.status).toBe('ready');
    expect(seen.data?.coverage.labelled_turns).toBe(2);
    await tick();
    expect(seen.status).toBe('ready');
    expect(seen.data?.coverage.labelled_turns).toBe(2);
    // A failure doesn't stop the polling: the next period tries again.
    await tick();
    expect(seen.data?.coverage.labelled_turns).toBe(9);
  });

  it('pauses while the tab is hidden and asks again on return', async () => {
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(respond(body(12, 30)));
    await mount();
    hidden = true;
    await tick();
    await tick();
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    hidden = false;
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
    expect(seen.data?.coverage.labelled_turns).toBe(12);
  });

  it('drops a background answer that lands after a newer request', async () => {
    let resolveStale: (value: unknown) => void = () => undefined;
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveStale = resolve;
        }),
      )
      .mockReturnValueOnce(respond(body(20, 22)));
    await mount();
    await tick();
    // Retry asks again in the foreground while the poll is in flight.
    await act(async () => seen.retry());
    expect(seen.data?.coverage.labelled_turns).toBe(20);
    await act(async () => {
      resolveStale({ ok: true, json: () => Promise.resolve(body(5, 37)) });
    });
    expect(seen.data?.coverage.labelled_turns).toBe(20);
  });

  it('does not poll while the event stream is healthy and refreshes on matching insights.updated', async () => {
    store.notifications = {
      health: 'healthy',
      insightsVersion: 0,
      insightsVersionsByAgent: {},
    };
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(respond(body(10, 32)));
    await mount();
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    await tick(INSIGHTS_REFRESH_MS * 3);
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    // Event for another agent is ignored.
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { other: 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    // Event without agent_id is ignored on an agent-scoped view.
    store.notifications = {
      health: 'healthy',
      insightsVersion: 2,
      insightsVersionsByAgent: { other: 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    // Event for this agent triggers a quiet refresh.
    store.notifications = {
      health: 'healthy',
      insightsVersion: 3,
      insightsVersionsByAgent: { other: 1, 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
    expect(seen.data?.coverage.labelled_turns).toBe(10);
  });

  it('catches up once when the event stream reconnects after being unhealthy', async () => {
    store.notifications = { health: 'unhealthy', insightsVersion: 0 };
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(respond(body(7, 35)));
    await mount();
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    store.notifications = { health: 'healthy', insightsVersion: 0 };
    await act(async () => root.render(createElement(Probe)));
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
    expect(seen.data?.coverage.labelled_turns).toBe(7);

    // No further polling now that the stream is healthy.
    await tick(INSIGHTS_REFRESH_MS * 2);
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
  });

  it('defers a matching event while hidden and refreshes when the tab returns', async () => {
    store.notifications = {
      health: 'healthy',
      insightsVersion: 0,
      insightsVersionsByAgent: {},
    };
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(respond(body(15, 27)));
    await mount();
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    hidden = true;
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    hidden = false;
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
    expect(seen.data?.coverage.labelled_turns).toBe(15);
  });

  it('does not supersede an unfinished initial load when returning to the tab', async () => {
    let resolveInitial: (value: unknown) => void = () => undefined;
    store.notifications = {
      health: 'healthy',
      insightsVersion: 0,
      insightsVersionsByAgent: {},
    };
    getConversationInsights
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveInitial = resolve;
        }),
      )
      .mockReturnValueOnce(respond(body(12, 30)));

    act(() => root.render(createElement(Probe)));
    expect(seen.status).toBe('loading');
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    // Matching event arrives while hidden and initial load is still in flight.
    hidden = true;
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    // Tab becomes visible while initial load is still unfinished: must NOT supersede it.
    hidden = false;
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    // Once initial load resolves, the deferred refresh runs quietly.
    await act(async () => {
      resolveInitial({ ok: true, json: () => Promise.resolve(body(2, 40)) });
    });
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
    expect(seen.status).toBe('ready');
    expect(seen.data?.coverage.labelled_turns).toBe(12);
  });

  it('preserves a newer hidden invalidation when an older background response resolves', async () => {
    let resolveBg: (value: unknown) => void = () => undefined;
    store.notifications = {
      health: 'healthy',
      insightsVersion: 0,
      insightsVersionsByAgent: {},
    };
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveBg = resolve;
        }),
      )
      .mockReturnValueOnce(respond(body(18, 24)));

    await mount();
    expect(getConversationInsights).toHaveBeenCalledTimes(1);

    // First event starts a background refresh.
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    expect(getConversationInsights).toHaveBeenCalledTimes(2);

    // Second event arrives while tab is hidden and first background read is in flight.
    hidden = true;
    store.notifications = {
      health: 'healthy',
      insightsVersion: 2,
      insightsVersionsByAgent: { 'agent-1': 2 },
    };
    await act(async () => root.render(createElement(Probe)));

    // Older background response resolves; it must NOT drop the newer hidden invalidation.
    await act(async () => {
      resolveBg({ ok: true, json: () => Promise.resolve(body(6, 36)) });
    });
    await flush();

    // Returning to the tab triggers the deferred refresh for the newer event.
    hidden = false;
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(3);
    expect(seen.data?.coverage.labelled_turns).toBe(18);
  });

  it('does not schedule a retry if a background request fails after unmount', async () => {
    let rejectBg: (err: unknown) => void = () => undefined;
    store.notifications = {
      health: 'healthy',
      insightsVersion: 0,
      insightsVersionsByAgent: {},
    };
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockReturnValueOnce(
        new Promise((_, reject) => {
          rejectBg = reject;
        }),
      );

    await mount();
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    expect(getConversationInsights).toHaveBeenCalledTimes(2);

    act(() => root.unmount());
    await act(async () => {
      rejectBg({ status: 503 });
    });
    await tick(10_000);
    expect(getConversationInsights).toHaveBeenCalledTimes(2);
  });

  it('skips the transient background retry when the tab becomes hidden before it fires', async () => {
    store.notifications = {
      health: 'healthy',
      insightsVersion: 0,
      insightsVersionsByAgent: {},
    };
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockResolvedValueOnce({ ok: false, status: 503 })
      .mockReturnValueOnce(respond(body(14, 28)));

    await mount();
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);

    // Tab hides before the 5s retry timer fires -> retry must be skipped.
    hidden = true;
    await tick(10_000);
    expect(getConversationInsights).toHaveBeenCalledTimes(2);

    // Visibility return catches up from the preserved pendingRefresh flag.
    hidden = false;
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(3);
    expect(seen.data?.coverage.labelled_turns).toBe(14);
  });

  it('skips the transient background retry when stream health drops to unhealthy before it fires', async () => {
    store.notifications = {
      health: 'healthy',
      insightsVersion: 0,
      insightsVersionsByAgent: {},
    };
    getConversationInsights
      .mockReturnValueOnce(respond(body(2, 40)))
      .mockResolvedValueOnce({ ok: false, status: 503 })
      .mockReturnValueOnce(respond(body(16, 26)));

    await mount();
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(2);

    // Stream switches healthy -> unhealthy before the 5s retry timer fires.
    store.notifications = {
      health: 'unhealthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    await tick(10_000);
    // Scheduled 5s retry was skipped (no fetch before the 60s unhealthy poll).
    expect(getConversationInsights).toHaveBeenCalledTimes(2);

    // Reconnecting healthy triggers catch-up from the preserved pendingRefresh flag.
    store.notifications = {
      health: 'healthy',
      insightsVersion: 1,
      insightsVersionsByAgent: { 'agent-1': 1 },
    };
    await act(async () => root.render(createElement(Probe)));
    await flush();
    expect(getConversationInsights).toHaveBeenCalledTimes(3);
    expect(seen.data?.coverage.labelled_turns).toBe(16);
  });
});
