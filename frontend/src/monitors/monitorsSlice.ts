import {
  createAsyncThunk,
  createSelector,
  createSlice,
  PayloadAction,
} from '@reduxjs/toolkit';

import monitorsService from '../api/services/monitorsService';
import {
  sseEventReceived,
  type SSEEvent,
} from '../notifications/notificationsSlice';
import type { Monitor, MonitorLink, MonitorUpdatedPayload } from './types';

export type MonitorsState = {
  /** Every monitor the client knows, by id (from the list or from events). */
  byId: Record<string, Monitor>;
  /** Ids in list order (newest first). */
  order: string[];
  loaded: boolean;
  loading: boolean;
  error: string | null;
  /** Partial updates received while the current list request was in flight. */
  loadingList?: {
    requestId: string;
    changes: Record<string, Partial<Monitor>>;
    secretChanges: Record<
      string,
      Pick<MonitorLink, 'id' | 'has_secret' | 'secret_exposed'>
    >;
  };
  lastEventAt?: Record<string, number>;
};

const initialState: MonitorsState = {
  byId: {},
  lastEventAt: {},
  order: [],
  loaded: false,
  loading: false,
  error: null,
};

export const MONITOR_UPDATED = 'monitor.updated';

export const loadMonitors = createAsyncThunk<
  Monitor[],
  { token: string | null }
>('monitors/load', async ({ token }) => monitorsService.list(token));

export const actOnMonitor = createAsyncThunk<
  Monitor,
  { id: string; action: 'pause' | 'resume' | 'cancel'; token: string | null }
>('monitors/act', async ({ id, action, token }) =>
  monitorsService.act(id, action, token),
);

const terminal = (status: Monitor['status']) =>
  status === 'completed' || status === 'cancelled';

/** Check numbers take priority. Older servers only send the check time. */
function olderCheck(update: Partial<Monitor>, current: Monitor) {
  if (update.status && terminal(update.status)) return false;
  if (
    update.check_count !== undefined &&
    update.check_count !== current.check_count
  )
    return update.check_count < current.check_count;
  return (
    Date.parse(update.last_checked_at ?? '') <
    Date.parse(current.last_checked_at ?? '')
  );
}

const liveWebhook = (link: MonitorLink) =>
  link.kind === 'webhook' && !link.revoked && (link.state ?? 'live') === 'live';

function upsert(
  state: MonitorsState,
  monitor: Monitor,
  changes: Partial<Monitor> = monitor,
) {
  const id = monitor.monitor_id;
  if (!state.byId[id]) state.order.unshift(id);
  state.byId[id] = monitor;
  if (state.loadingList) {
    state.loadingList.changes[id] = {
      ...state.loadingList.changes[id],
      ...changes,
    };
  }
}

/** Carry sparse updates within a state but never carry a pause into another state. */
function eventChanges(
  payload: MonitorUpdatedPayload,
  known?: Monitor,
): Partial<Monitor> {
  const changes: Partial<Monitor> = {
    status: payload.status,
    wakes_left: payload.wakes_left,
    last_checked_at: payload.last_checked_at,
  };
  if (payload.check_count !== undefined)
    changes.check_count = payload.check_count;
  if (payload.last_error !== undefined) changes.last_error = payload.last_error;
  if (payload.paused_reason !== undefined || known?.status !== payload.status)
    changes.paused_reason = payload.paused_reason ?? null;
  if (payload.status !== 'paused') changes.paused_kind = null;
  else if (payload.paused_kind !== undefined || known?.status !== 'paused')
    changes.paused_kind = payload.paused_kind ?? null;
  return changes;
}

/** A monitor the list hasn't loaded yet, known only from its event. */
const fromEvent = (payload: MonitorUpdatedPayload): Monitor => ({
  monitor_id: payload.monitor_id,
  description: '',
  status: payload.status,
  source_type: 'webpage',
  watching: '',
  target: null,
  interval: null,
  interval_seconds: null,
  conversation_id: payload.conversation_id,
  agent_id: null,
  created_at: null,
  expires_at: null,
  next_check_at: null,
  last_checked_at: payload.last_checked_at,
  last_changed_at: null,
  last_woken_at: null,
  check_count: payload.check_count ?? 0,
  wake_count: 0,
  max_wakes: payload.wakes_left,
  wakes_left: payload.wakes_left,
  last_error: payload.last_error ?? null,
  paused_reason: payload.paused_reason ?? null,
  paused_kind:
    payload.status === 'paused' ? (payload.paused_kind ?? null) : null,
  approval_required: false,
});

const monitorsSlice = createSlice({
  name: 'monitors',
  initialState,
  reducers: {
    // Only metadata belongs in Redux. A revealed secret never leaves its panel.
    linkSecretChanged(
      state,
      action: PayloadAction<{ monitorId: string; exposed?: boolean }>,
    ) {
      const { monitorId, exposed } = action.payload;
      const monitor = state.byId[monitorId];
      const link = monitor?.links?.find(liveWebhook);
      if (!link) return;
      const flags =
        exposed === undefined
          ? { has_secret: true }
          : { secret_exposed: exposed };
      Object.assign(link, flags);
      if (state.loadingList) {
        const pending = state.loadingList.secretChanges;
        const previous = pending[monitorId];
        pending[monitorId] = {
          ...(previous?.id === link.id ? previous : { id: link.id }),
          ...flags,
        };
      }
    },
  },
  extraReducers: (builder) => {
    builder
      .addCase(loadMonitors.pending, (state, action) => {
        state.loading = true;
        state.error = null;
        state.loadingList = {
          requestId: action.meta.requestId,
          changes: {},
          secretChanges: {},
        };
      })
      .addCase(loadMonitors.fulfilled, (state, action) => {
        const pending = state.loadingList;
        if (pending?.requestId !== action.meta.requestId) return;
        state.loading = false;
        state.loaded = true;
        state.loadingList = undefined;
        const byId: Record<string, Monitor> = {};
        const order: string[] = [];
        for (const monitor of action.payload) {
          const id = monitor.monitor_id;
          const changes = pending.changes[id];
          const current =
            changes &&
            !terminal(monitor.status) &&
            !olderCheck(changes, monitor)
              ? { ...monitor, ...changes }
              : monitor;
          byId[id] = {
            ...current,
            paused_kind:
              current.status === 'paused'
                ? (current.paused_kind ?? null)
                : null,
          };
          const secret = pending.secretChanges[id];
          if (secret && !terminal(current.status)) {
            byId[id].links = current.links?.map((link) =>
              link.id === secret.id && liveWebhook(link)
                ? { ...link, ...secret }
                : link,
            );
          }
          order.push(id);
        }
        // The event may describe a monitor created since this request began.
        for (const id of Object.keys(pending.changes)) {
          if (!byId[id] && state.byId[id]) {
            byId[id] = state.byId[id];
            order.unshift(id);
          }
        }
        state.byId = byId;
        state.order = order;
      })
      .addCase(loadMonitors.rejected, (state, action) => {
        if (state.loadingList?.requestId !== action.meta.requestId) return;
        state.loadingList = undefined;
        state.loading = false;
        state.error = action.error.message ?? 'error';
      })
      .addCase(actOnMonitor.fulfilled, (state, action) => {
        const monitor = action.payload;
        const known = state.byId[monitor.monitor_id];
        if (known && terminal(known.status) && monitor.status !== known.status)
          return;
        upsert(state, {
          ...monitor,
          paused_kind:
            monitor.status === 'paused' ? (monitor.paused_kind ?? null) : null,
        });
      })
      .addMatcher(
        (action) => action.type === sseEventReceived.type,
        (state, action: PayloadAction<SSEEvent>) => {
          if (action.payload.type !== MONITOR_UPDATED) return;
          const payload = action.payload.payload as
            MonitorUpdatedPayload | undefined;
          if (!payload?.monitor_id) return;
          const known = state.byId[payload.monitor_id];
          const time = Date.parse(action.payload.ts ?? '');
          if (time < (state.lastEventAt?.[payload.monitor_id] ?? 0)) return;
          if (known) {
            if (terminal(known.status) && known.status !== payload.status)
              return;
            if (olderCheck(payload, known)) return;
          }
          if (Number.isFinite(time))
            (state.lastEventAt ??= {})[payload.monitor_id] = time;
          const changes = eventChanges(payload, known);
          upsert(
            state,
            known ? { ...known, ...changes } : fromEvent(payload),
            changes,
          );
        },
      );
  },
});

export const { linkSecretChanged } = monitorsSlice.actions;
export default monitorsSlice.reducer;

/** Stores built for a single component in tests may have no monitors slice. */
export type WithMonitors = { monitors?: MonitorsState };

export const selectMonitorsState = (state: WithMonitors): MonitorsState =>
  state.monitors ?? initialState;

/**
 * Each monitor's id and status, as a key, or null until the list has loaded.
 * It moves when a monitor is created, paused, resumed, cancelled or ends, not
 * on a plain check: the Calendar follows it to redraw Watching.
 */
export const selectMonitorStatusKey = (state: WithMonitors): string | null => {
  const { loaded, order, byId } = selectMonitorsState(state);
  if (!loaded) return null;
  return order
    .map((id) => `${id}:${byId[id]?.status ?? ''}`)
    .sort()
    .join('|');
};

export const selectMonitors = createSelector(
  [selectMonitorsState],
  ({ order, byId }): Monitor[] =>
    order.map((id) => byId[id]).filter((m): m is Monitor => Boolean(m)),
);

/** True while some monitor of this conversation is active (the "watching" mark). */
/** One monitor, when the store knows it. */
export const selectMonitor = (
  state: WithMonitors,
  monitorId: string,
): Monitor | undefined => selectMonitorsState(state).byId[monitorId];

export const selectIsWatching = (
  state: WithMonitors,
  conversationId: string,
): boolean => {
  const { order, byId } = selectMonitorsState(state);
  return order.some((id) => {
    const monitor = byId[id];
    return (
      monitor?.conversation_id === conversationId && monitor.status === 'active'
    );
  });
};
