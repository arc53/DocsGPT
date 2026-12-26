import { createSelector, createSlice, PayloadAction } from '@reduxjs/toolkit';

import { RootState } from '../store';
import { loadDismissed, saveDismissed } from './dismissedPersistence';

const DISMISSED_SHARE_NOTIFICATIONS_STORAGE_KEY =
  'docsgpt:dismissedShareNotifications';

/**
 * Envelope shape published by the backend SSE endpoint
 * (`application/events/publisher.py`). Mirrors the wire JSON 1:1.
 */
export interface SSEEvent<P = Record<string, unknown>> {
  id?: string;
  type: string;
  ts?: string;
  user_id?: string;
  topic?: string;
  scope?: { kind: string; id: string };
  payload?: P;
}

/**
 * Connection-health state machine the rest of the app reads via
 * ``selectPushChannelHealthy`` to gate polling-fallback behaviour.
 *
 * - ``connecting`` — initial fetch in flight, or reconnecting after drop.
 * - ``healthy`` — at least one event (data or keepalive) received and
 *   the stream has been open >2s.
 * - ``unhealthy`` — last attempt failed or has been dropped without a
 *   successful re-establish; fall back to polling.
 */
export type PushHealth = 'connecting' | 'healthy' | 'unhealthy';

interface NotificationsState {
  health: PushHealth;
  /** Most-recent server-issued id; sent back as ``Last-Event-ID`` on reconnect. */
  lastEventId: string | null;
  /** Bounded ring of recent events for the in-app notifications surface. */
  recentEvents: SSEEvent[];
  /**
   * Monotonic counters for ``insights.updated`` events, kept outside the
   * bounded ``recentEvents`` ring so large bursts cannot drop an invalidation.
   */
  insightsVersion: number;
  insightsVersionsByAgent: Record<string, number>;
  /**
   * Event ids of team-sharing notifications (``team.member_added`` /
   * ``resource.shared``) the user dismissed or that auto-dismissed,
   * persisted so SSE backlog replay doesn't re-pop them. Entries are
   * evicted by TTL first, then by FIFO cap.
   */
  dismissedShareNotifications: Array<{ id: string; at: number }>;
}

const RECENT_EVENTS_CAP = 100;
const DISMISSED_SHARE_NOTIFICATIONS_CAP = 200;
const DISMISSED_SHARE_NOTIFICATIONS_TTL_MS = 24 * 60 * 60 * 1000;

const initialState: NotificationsState = {
  health: 'connecting',
  lastEventId: null,
  recentEvents: [],
  insightsVersion: 0,
  insightsVersionsByAgent: {},
  // Hydrate from localStorage: SSE backlog replay re-delivers the
  // originating envelopes on reload.
  dismissedShareNotifications: loadDismissed(
    DISMISSED_SHARE_NOTIFICATIONS_STORAGE_KEY,
    DISMISSED_SHARE_NOTIFICATIONS_TTL_MS,
  ),
};

export const notificationsSlice = createSlice({
  name: 'notifications',
  initialState,
  reducers: {
    sseEventReceived: (state, action: PayloadAction<SSEEvent>) => {
      const e = action.payload;
      // Drop immediate duplicates. Snapshot replay + live tail can
      // both deliver the same id when the live pubsub frame and the
      // replay XRANGE overlap, and consumers that walk
      // ``recentEvents`` (FileTree, ConnectorTree, MCPServerModal, the
      // notification toasts) would otherwise act on the same envelope
      // twice. The route's dedup floor catches the common case; this
      // is a belt-and-suspenders for in-tab StrictMode double-mounts
      // and any envelope that slips through with the same id.
      if (e.id && state.recentEvents[0]?.id === e.id) return;
      state.recentEvents.unshift(e);
      if (state.recentEvents.length > RECENT_EVENTS_CAP) {
        state.recentEvents.length = RECENT_EVENTS_CAP;
      }
      if (e.id) state.lastEventId = e.id;
      if (e.type === 'insights.updated') {
        state.insightsVersion += 1;
        const agentId = (e.payload as { agent_id?: unknown } | undefined)
          ?.agent_id;
        if (typeof agentId === 'string' && agentId) {
          state.insightsVersionsByAgent[agentId] =
            (state.insightsVersionsByAgent[agentId] ?? 0) + 1;
        }
      }
    },
    sseHealthChanged: (state, action: PayloadAction<PushHealth>) => {
      state.health = action.payload;
    },
    sseLastEventIdReset: (state) => {
      // Backlog truncated — drop the cursor so the next reconnect
      // doesn't try to resume past the retained window.
      state.lastEventId = null;
    },
    /**
     * Advance the cursor without recording an event. Fired for every
     * id-bearing frame including keepalives and id-only comments,
     * so the slice cursor tracks the freshest id the wire has
     * delivered even when no envelope was dispatched. Without this,
     * ``lastEventId`` would only advance via ``sseEventReceived`` and
     * a long quiet period of keepalives would leave it stale —
     * eventually re-snapshotting the same backlog on each reconnect
     * and exhausting the per-user replay budget.
     */
    sseLastEventIdAdvanced: (state, action: PayloadAction<string>) => {
      state.lastEventId = action.payload;
    },
    /**
     * Suppress a team-sharing notification (``team.member_added`` /
     * ``resource.shared``) by SSE event id — fired on close OR on the
     * informational auto-dismiss timer. Persisted so backlog replay on
     * reload doesn't re-pop an already-seen notification.
     */
    dismissShareNotification: (state, action: PayloadAction<string>) => {
      const id = action.payload;
      const now = Date.now();
      const cutoff = now - DISMISSED_SHARE_NOTIFICATIONS_TTL_MS;
      state.dismissedShareNotifications =
        state.dismissedShareNotifications.filter(
          (entry) => entry.at >= cutoff && entry.id !== id,
        );
      state.dismissedShareNotifications.push({ id, at: now });
      if (
        state.dismissedShareNotifications.length >
        DISMISSED_SHARE_NOTIFICATIONS_CAP
      ) {
        state.dismissedShareNotifications =
          state.dismissedShareNotifications.slice(
            -DISMISSED_SHARE_NOTIFICATIONS_CAP,
          );
      }
      saveDismissed(
        DISMISSED_SHARE_NOTIFICATIONS_STORAGE_KEY,
        state.dismissedShareNotifications,
      );
    },
  },
});

export const {
  sseEventReceived,
  sseHealthChanged,
  sseLastEventIdReset,
  sseLastEventIdAdvanced,
  dismissShareNotification,
} = notificationsSlice.actions;

export const selectPushChannelHealthy = (state: RootState): boolean =>
  state.notifications.health === 'healthy';

export const selectLastEventId = (state: RootState): string | null =>
  state.notifications.lastEventId;

export const selectRecentEvents = (state: RootState): SSEEvent[] =>
  state.notifications.recentEvents;

export const selectInsightsVersion = (
  state: {
    notifications?: {
      insightsVersion?: number;
      insightsVersionsByAgent?: Record<string, number>;
    };
  },
  agentId?: string,
): number =>
  agentId
    ? (state.notifications?.insightsVersionsByAgent?.[agentId] ?? 0)
    : (state.notifications?.insightsVersion ?? 0);

// Memoised so ``useSelector`` consumers don't re-render on every
// unrelated ``notifications`` state change: the projected ``.map`` would
// otherwise return a fresh array each call.
export const selectDismissedShareNotifications = createSelector(
  (state: RootState) => state.notifications.dismissedShareNotifications,
  (entries) => entries.map((entry) => entry.id),
);

export default notificationsSlice.reducer;
