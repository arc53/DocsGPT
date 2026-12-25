import { useCallback, useEffect, useRef, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import type {
  PushHealth,
  SSEEvent,
} from '../../notifications/notificationsSlice';
import { selectToken } from '../../preferences/preferenceSlice';
import type { ConversationInsights } from '../types';
import {
  insightsState,
  type InsightsFetchStatus,
  type InsightsState,
} from './format';

/**
 * How often the page asks again while the sweep is still labelling the
 * window. The sweep runs every few minutes, so a minute keeps the progress
 * bar and the partial figures close behind it without asking for nothing.
 */
export const INSIGHTS_REFRESH_MS = 60_000;

/** The states the sweep is still working through, so worth asking again. */
const STILL_LABELLING: InsightsState[] = ['analyzing', 'partial'];

/** One read of the window's insights; rejects unless it succeeded. */
async function fetchInsights(
  agentId: string | undefined,
  filter: string,
  token: string | null,
): Promise<ConversationInsights> {
  const response = await userService.getConversationInsights(
    { api_key_id: agentId, filter_option: filter },
    token,
  );
  if (!response.ok) throw response;
  const body: ConversationInsights = await response.json();
  if (!body?.success) throw new Error('conversation insights');
  return body;
}

/**
 * The window's conversation insights (POST /api/get_conversation_insights),
 * fetched again when the agent or the time filter changes.
 *
 * While the sweep is still labelling the window (`analyzing` or `partial`)
 * it also asks again every `INSIGHTS_REFRESH_MS`, and as soon as a hidden tab
 * comes back, until the window is labelled. Those refreshes are quiet: the
 * current figures stay on screen until the new ones arrive, and a failed
 * refresh keeps them (the next period tries again).
 *
 * Args:
 *   agentId: The agent's id, or nothing for the whole account.
 *   filter: The page's time filter (`last_30_days`).
 *
 * Returns:
 *   The fetch status, the response once it is `ready`, the days labels are
 *   kept as the last answer said (kept while a new window loads), a
 *   foreground `retry` and a `refresh` that keeps the current figures on
 *   screen.
 */
export function useConversationInsights(
  agentId: string | undefined,
  filter: string,
) {
  const token = useSelector(selectToken);
  const streamHealth = useSelector(
    (state: { notifications?: { health?: PushHealth } }) =>
      state.notifications?.health,
  );
  const streamHealthy = streamHealth === 'healthy';
  const recentEvents = useSelector(
    (state: { notifications?: { recentEvents?: SSEEvent[] } }) =>
      state.notifications?.recentEvents,
  );
  const [state, setState] = useState<{
    status: InsightsFetchStatus;
    data: ConversationInsights | null;
  }>({ status: 'loading', data: null });
  // A response lands only if no newer request was issued meanwhile, so a
  // slow answer for an old filter can't replace the current one.
  const requestId = useRef(0);
  // The days labels are kept, from the last answer that said: `data` is
  // null while a new window loads, and the window select must not offer
  // the longer windows meanwhile.
  const [retentionDays, setRetentionDays] = useState<number | undefined>();

  const read = useCallback(
    (background: boolean) => {
      const id = ++requestId.current;
      if (!background) setState({ status: 'loading', data: null });
      fetchInsights(agentId, filter, token)
        .then((body) => {
          if (id !== requestId.current) return;
          setState({ status: 'ready', data: body });
          if (typeof body.retention_days === 'number')
            setRetentionDays(body.retention_days);
        })
        .catch((error) => {
          const denied = [401, 403, 404].includes(error?.status);
          if ((!background || denied) && id === requestId.current)
            setState({ status: 'error', data: null });
        });
    },
    [agentId, filter, token],
  );
  const retry = useCallback(() => read(false), [read]);
  const activeRead = useRef(read);
  useEffect(() => {
    activeRead.current = read;
    retry();
  }, [read, retry]);
  const refresh = useCallback(() => {
    // A promotion can finish after the user has switched agents or windows.
    if (read === activeRead.current) read(true);
  }, [read]);

  const labelling = STILL_LABELLING.includes(
    insightsState(state.status, state.data),
  );

  // Defer event/reconnect refreshes while the tab is hidden or the initial
  // request is still loading, so we never drop an update or supersede the
  // initial load with a silent background failure.
  const pendingRefresh = useRef(false);
  const statusRef = useRef(state.status);
  statusRef.current = state.status;

  const requestQuietRefresh = useCallback(() => {
    if (document.hidden || statusRef.current === 'loading') {
      pendingRefresh.current = true;
      return;
    }
    pendingRefresh.current = false;
    refresh();
  }, [refresh]);

  useEffect(() => {
    if (
      state.status !== 'loading' &&
      pendingRefresh.current &&
      !document.hidden
    ) {
      pendingRefresh.current = false;
      refresh();
    }
  }, [state.status, refresh]);

  // Scan all unseen events in the ring buffer (newest first) so a burst of
  // events in one SSE chunk cannot hide a matching `insights.updated`.
  const seenEvent = useRef<SSEEvent | undefined>(recentEvents?.[0]);
  useEffect(() => {
    if (!recentEvents?.length) return;
    const cursor = seenEvent.current;
    if (recentEvents[0] === cursor) return;
    seenEvent.current = recentEvents[0];
    let matched = false;
    for (const event of recentEvents) {
      if (event === cursor) break;
      if (event.type !== 'insights.updated') continue;
      const eventAgentId = (event.payload as { agent_id?: string } | undefined)
        ?.agent_id;
      if (agentId && eventAgentId !== agentId) continue;
      matched = true;
      break;
    }
    if (matched) requestQuietRefresh();
  }, [recentEvents, agentId, requestQuietRefresh]);

  // Catch up once when the event stream reconnects after being unhealthy.
  const sawUnhealthy = useRef(false);
  useEffect(() => {
    if (streamHealth === 'unhealthy') {
      sawUnhealthy.current = true;
      return;
    }
    if (streamHealthy && sawUnhealthy.current) {
      sawUnhealthy.current = false;
      requestQuietRefresh();
    }
  }, [streamHealth, streamHealthy, requestQuietRefresh]);

  // Always flush any deferred refresh when the tab becomes visible again.
  useEffect(() => {
    const onVisible = () => {
      if (!document.hidden && pendingRefresh.current) {
        pendingRefresh.current = false;
        refresh();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => document.removeEventListener('visibilitychange', onVisible);
  }, [refresh]);

  // Fall back to polling only while the event stream is not healthy.
  useEffect(() => {
    if (!labelling || streamHealthy) return;
    const poll = () => {
      if (!document.hidden) refresh();
    };
    const timer = window.setInterval(poll, INSIGHTS_REFRESH_MS);
    document.addEventListener('visibilitychange', poll);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', poll);
    };
  }, [labelling, streamHealthy, refresh]);

  return { ...state, retentionDays, retry, refresh };
}
