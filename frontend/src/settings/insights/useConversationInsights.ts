import { useCallback, useEffect, useRef, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import {
  selectInsightsVersion,
  type PushHealth,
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

/** Wait before retrying a transient failed event/reconnect refresh. */
const INSIGHTS_RETRY_MS = 5_000;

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
  const streamHealthyRef = useRef(streamHealthy);
  streamHealthyRef.current = streamHealthy;
  const insightsVersion = useSelector(
    (state: {
      notifications?: {
        insightsVersion?: number;
        insightsVersionsByAgent?: Record<string, number>;
      };
    }) => selectInsightsVersion(state, agentId),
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
  const pendingRefresh = useRef(false);
  const invalidationSeq = useRef(0);
  const backgroundRetryTimer = useRef<number | undefined>(undefined);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      requestId.current += 1;
      window.clearTimeout(backgroundRetryTimer.current);
      backgroundRetryTimer.current = undefined;
    };
  }, []);

  useEffect(() => {
    pendingRefresh.current = false;
    return () => {
      window.clearTimeout(backgroundRetryTimer.current);
      backgroundRetryTimer.current = undefined;
    };
  }, [agentId, filter, token]);

  const read = useCallback(
    (background: boolean) => {
      if (!mountedRef.current) return;
      const id = ++requestId.current;
      const issuedSeq = invalidationSeq.current;
      window.clearTimeout(backgroundRetryTimer.current);
      backgroundRetryTimer.current = undefined;
      if (!background) {
        statusRef.current = 'loading';
        setState({ status: 'loading', data: null });
      }
      fetchInsights(agentId, filter, token)
        .then((body) => {
          if (!mountedRef.current || id !== requestId.current) return;
          if (background && invalidationSeq.current === issuedSeq) {
            pendingRefresh.current = false;
          }
          setState({ status: 'ready', data: body });
          if (typeof body.retention_days === 'number')
            setRetentionDays(body.retention_days);
        })
        .catch((error) => {
          if (!mountedRef.current || id !== requestId.current) return;
          const denied = [401, 403, 404].includes(error?.status);
          if (!background || denied) {
            pendingRefresh.current = false;
            setState({ status: 'error', data: null });
            return;
          }
          // Retain the invalidation across transient background failures so an
          // event/reconnect update is not dropped while the stream is healthy.
          pendingRefresh.current = true;
          if (!document.hidden && streamHealthyRef.current) {
            backgroundRetryTimer.current = window.setTimeout(() => {
              backgroundRetryTimer.current = undefined;
              if (
                mountedRef.current &&
                !document.hidden &&
                streamHealthyRef.current
              ) {
                activeRead.current(true);
              }
            }, INSIGHTS_RETRY_MS);
          }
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
  const statusRef = useRef(state.status);
  statusRef.current = state.status;

  const requestQuietRefresh = useCallback(() => {
    invalidationSeq.current += 1;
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

  // Track `insights.updated` via monotonic counters outside the bounded
  // `recentEvents` ring so large bursts cannot drop an invalidation.
  const seenInsightsVersion = useRef(insightsVersion);
  useEffect(() => {
    if (insightsVersion === seenInsightsVersion.current) return;
    seenInsightsVersion.current = insightsVersion;
    requestQuietRefresh();
  }, [insightsVersion, requestQuietRefresh]);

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

  // Always flush any deferred refresh when the tab becomes visible again,
  // using requestQuietRefresh so an unfinished initial load is never superseded.
  useEffect(() => {
    const onVisible = () => {
      if (!document.hidden && pendingRefresh.current) {
        requestQuietRefresh();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => document.removeEventListener('visibilitychange', onVisible);
  }, [requestQuietRefresh]);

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
