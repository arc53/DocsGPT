import { useEffect, useRef } from 'react';
import { useDispatch, useSelector } from 'react-redux';

import { usePageVisible } from '../backgroundJobs/usePageVisible';
import type { PushHealth } from '../notifications/notificationsSlice';
import { selectToken } from '../preferences/preferenceSlice';
import type { AppDispatch } from '../store';
import type { WorkspaceState } from '../workspace/workspaceSlice';
import {
  loadActivityNow,
  resetActivity,
  selectActivityError,
} from './activitySlice';

/**
 * Fallback refresh while the event stream is down or a refresh failed.
 */
export const ACTIVITY_REFRESH_MS = 60_000;

/**
 * Slow safety reconciliation while the stream is healthy, so silent heartbeat
 * expiries and 24-hour time-window counts (`next_24h`, `failed_24h`) still
 * settle without minute-by-minute polling.
 */
export const ACTIVITY_SAFETY_REFRESH_MS = 5 * 60_000;

/**
 * Keeps the Activity snapshot loaded for the whole app: the sidebar's marks
 * and count read it. Loads per token, workspace, and when the tab comes back
 * into view; `activityListenerMiddleware` refetches after the events that
 * change it. Falls back to a timer only while the event stream is down, and
 * catches up once when it reconnects.
 */
export default function useActivityLoader(): void {
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const workspaceId = useSelector(
    (state: { workspace?: WorkspaceState }) => state.workspace?.current,
  );
  const streamHealth = useSelector(
    (state: { notifications?: { health?: PushHealth } }) =>
      state.notifications?.health,
  );
  const streamHealthy = streamHealth === 'healthy';
  const hasError = useSelector(selectActivityError);
  const visible = usePageVisible();
  const loadedFor = useRef(token);
  const sawUnhealthy = useRef(false);

  useEffect(() => {
    if (loadedFor.current === token) return;
    loadedFor.current = token;
    dispatch(resetActivity());
  }, [dispatch, token]);

  useEffect(() => {
    if (!visible) return;
    void dispatch(loadActivityNow('poll'));
  }, [dispatch, token, visible, workspaceId]);

  useEffect(() => {
    if (streamHealth === 'unhealthy') {
      sawUnhealthy.current = true;
      return;
    }
    if (streamHealthy && sawUnhealthy.current) {
      sawUnhealthy.current = false;
      if (visible) void dispatch(loadActivityNow('poll'));
    }
  }, [dispatch, streamHealth, streamHealthy, visible]);

  useEffect(() => {
    if (!visible) return;
    const intervalMs =
      streamHealthy && !hasError
        ? ACTIVITY_SAFETY_REFRESH_MS
        : ACTIVITY_REFRESH_MS;
    const timer = window.setInterval(
      () => void dispatch(loadActivityNow('poll')),
      intervalMs,
    );
    return () => window.clearInterval(timer);
  }, [dispatch, token, visible, workspaceId, streamHealthy, hasError]);
}
