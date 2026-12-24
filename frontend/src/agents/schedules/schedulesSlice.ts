import {
  createAsyncThunk,
  createSlice,
  miniSerializeError,
  PayloadAction,
  type SerializedError,
} from '@reduxjs/toolkit';

import payerService from '../../api/services/payerService';
import schedulesService from '../../api/services/schedulesService';
import {
  sseEventReceived,
  type SSEEvent,
} from '../../notifications/notificationsSlice';
import type {
  Schedule,
  ScheduleCreatePayload,
  ScheduleRun,
  ScheduleStatus,
  ScheduleUpdatePayload,
  UserSchedule,
} from '../types/schedule';
import { switchWorkspace } from '../../workspace/workspaceSlice';

/** Runs per request; a shorter page means the log has reached its oldest run. */
export const RUNS_PAGE_SIZE = 50;

// A success can arrive before either list. Only the loaded row tells us
// whether its failure count can be cleared (a paused schedule keeps it).
type SchedulePatch = Partial<Schedule> & { resetActiveFailures?: boolean };

export type SchedulesState = {
  byAgent: Record<string, Schedule[]>;
  /** A confirmed cancellation outlives its list row when a chat reopens. */
  cancelledIds: Record<string, true>;
  /** Only the latest request for each agent may change its list or error. */
  loadsByAgent: Record<
    string,
    {
      requestId: string;
      error: string | null;
      patches?: Record<string, SchedulePatch>;
    }
  >;
  /** The caller's schedules across agents (Activity › Schedules); null until loaded. */
  all: UserSchedule[] | null;
  allLoading: boolean;
  allError: boolean;
  /** The latest cross-agent load: only its answer is applied. */
  allRequestId: string | null;
  /**
   * The token `all` was loaded with. A load with another one (an account
   * switch without a page reload) clears it, so a failed load can't leave
   * the last account's schedules on screen.
   */
  allToken: string | null;
  /**
   * Schedules saved, changed by an SSE event or deleted while that load was
   * out. Its answer was read before them, so they are applied on top of it,
   * saves and events in the order they came.
   */
  allChangedSinceRequest: {
    changes: ({ saved: Schedule } | { id: string; patch: SchedulePatch })[];
    deleted: string[];
  };
  runsBySchedule: Record<string, ScheduleRun[]>;
  /** True once a schedule's oldest run is loaded. */
  runsEndBySchedule: Record<string, boolean>;
};

const initialState: SchedulesState = {
  byAgent: {},
  cancelledIds: {},
  loadsByAgent: {},
  all: null,
  allLoading: false,
  allError: false,
  allRequestId: null,
  allToken: null,
  allChangedSinceRequest: { changes: [], deleted: [] },
  runsBySchedule: {},
  runsEndBySchedule: {},
};

export const loadSchedulesForAgent = createAsyncThunk<
  { agentId: string; schedules: Schedule[] },
  { agentId: string; token: string | null; replay?: boolean },
  { state: { schedules: SchedulesState } }
>(
  'schedules/loadForAgent',
  async ({ agentId, token }) => {
    const r = await schedulesService.listForAgent(agentId, token);
    return { agentId, schedules: r.schedules };
  },
  {
    // Many cards can reopen together. A newly created task, on the other
    // hand, needs a fresh read even if an older list is on its way.
    condition: ({ replay, agentId }, { getState }) =>
      !replay || !getState().schedules.loadsByAgent[agentId]?.patches,
  },
);

export const loadAllSchedules = createAsyncThunk<
  UserSchedule[],
  { token: string | null }
>('schedules/loadAll', async ({ token }) => {
  const r = await schedulesService.listAll(token);
  return r.schedules;
});

/**
 * A refused save, as `unwrap` rejects with it: the message, the server's
 * `code` and, for `schedule_too_frequent`, the minimum gap between runs.
 */
export type ScheduleSaveError = SerializedError & {
  min_interval_seconds?: number;
};

const serializeSaveError = (error: unknown): ScheduleSaveError => {
  // A `ScheduleApiError` carries the answer's body.
  const minimum = (error as { body?: { min_interval_seconds?: unknown } })?.body
    ?.min_interval_seconds;
  return {
    ...miniSerializeError(error),
    ...(typeof minimum === 'number' ? { min_interval_seconds: minimum } : {}),
  };
};

export const createSchedule = createAsyncThunk<
  Schedule,
  {
    agentId: string;
    payload: ScheduleCreatePayload;
    token: string | null;
  },
  { serializedErrorType: ScheduleSaveError }
>(
  'schedules/create',
  async ({ agentId, payload, token }) => {
    const r = await schedulesService.create(agentId, payload, token);
    return r.schedule;
  },
  { serializeError: serializeSaveError },
);

export const updateSchedule = createAsyncThunk<
  Schedule,
  {
    id: string;
    payload: ScheduleUpdatePayload;
    token: string | null;
  },
  { serializedErrorType: ScheduleSaveError }
>(
  'schedules/update',
  async ({ id, payload, token }) => {
    const r = await schedulesService.update(id, payload, token);
    return r.schedule;
  },
  { serializeError: serializeSaveError },
);

export const setSchedulePaused = createAsyncThunk<
  Schedule,
  { id: string; action: 'pause' | 'resume'; token: string | null }
>('schedules/setPaused', async ({ id, action, token }) => {
  const r = await schedulesService.setPaused(id, action, token);
  return r.schedule;
});

export const deleteSchedule = createAsyncThunk<
  string,
  { id: string; token: string | null }
>('schedules/delete', async ({ id, token }) => {
  const result = await schedulesService.remove(id, token);
  // A refused delete answers `success: false`; reject so the row stays.
  if (result?.success === false) throw new Error('Failed to delete schedule');
  return id;
});

export const runScheduleNow = createAsyncThunk<
  { scheduleId: string; run: ScheduleRun },
  { id: string; token: string | null }
>('schedules/runNow', async ({ id, token }) => {
  const r = await schedulesService.runNow(id, token);
  return { scheduleId: id, run: r.run };
});

/**
 * Makes the caller the payer of a team agent's schedule. A refusal rejects
 * with the server's code (`max_schedules`, `workspace_role_required`…) on
 * the error, so the confirm can word it.
 */
export const takeOverSchedule = createAsyncThunk<
  Schedule,
  { id: string; token: string | null }
>('schedules/takeOver', async ({ id, token }) => {
  const r = await payerService.takeOverSchedule(id, token);
  return r.schedule;
});

export const loadRunsForSchedule = createAsyncThunk<
  { scheduleId: string; runs: ScheduleRun[]; offset: number; limit: number },
  {
    id: string;
    limit?: number;
    offset?: number;
    token: string | null;
  }
>('schedules/loadRuns', async ({ id, limit, offset, token }) => {
  const pageLimit = limit ?? RUNS_PAGE_SIZE;
  const pageOffset = offset ?? 0;
  const r = await schedulesService.listRuns(id, pageLimit, pageOffset, token);
  return {
    scheduleId: id,
    runs: r.runs,
    offset: pageOffset,
    limit: pageLimit,
  };
});

// A bare edit response omits payer state. Keep the list's context unless
// the schedule actually transitioned or the server sent an explicit clear.
const mergeSchedule = (
  current: Schedule,
  { resetActiveFailures, ...patch }: SchedulePatch,
): Schedule => {
  const next = { ...current, ...patch };
  if (next.status !== current.status) {
    next.autopaused = patch.autopaused ?? false;
    next.paused_for = patch.paused_for ?? null;
  }
  if (resetActiveFailures && next.status === 'active')
    next.consecutive_failure_count = 0;
  return next;
};

const upsert = (
  list: Schedule[],
  next: Schedule,
  fallback?: Schedule[] | null,
): Schedule[] => {
  const idx = list.findIndex((s) => s.id === next.id);
  if (idx === -1) {
    const prior = fallback?.find((s) => s.id === next.id);
    return [prior ? mergeSchedule(prior, next) : next, ...list];
  }
  const copy = list.slice();
  copy[idx] = mergeSchedule(list[idx], next);
  return copy;
};

const removeFrom = (list: Schedule[], id: string): Schedule[] =>
  list.filter((s) => s.id !== id);

// SSE delivers a partial schedule_run; stub the missing fields so RunLog
// renders cleanly until the next list refetch.
const stubRunDefaults = (
  scheduleId: string,
  ts: string | undefined,
): Omit<ScheduleRun, 'id' | 'status'> => {
  const now = ts ?? new Date().toISOString();
  return {
    schedule_id: scheduleId,
    user_id: '',
    agent_id: null,
    scheduled_for: now,
    trigger_source: 'cron',
    started_at: now,
    finished_at: now,
    output: null,
    output_truncated: false,
    error: null,
    error_type: null,
    prompt_tokens: 0,
    generated_tokens: 0,
    conversation_id: null,
    message_id: null,
    celery_task_id: null,
    created_at: now,
    updated_at: now,
  };
};

const upsertRunDelta = (
  state: SchedulesState,
  scheduleId: string,
  delta: Partial<ScheduleRun> & { id: string; status: ScheduleRun['status'] },
  ts: string | undefined,
): void => {
  const list = state.runsBySchedule[scheduleId] ?? [];
  const idx = list.findIndex((r) => r.id === delta.id);
  if (idx === -1) {
    const stub: ScheduleRun = { ...stubRunDefaults(scheduleId, ts), ...delta };
    state.runsBySchedule[scheduleId] = [stub, ...list];
    return;
  }
  list[idx] = { ...list[idx], ...delta };
};

/**
 * Puts a schedule's new state in every list that holds it. A row of the
 * cross-agent list keeps its names, which a mutation response doesn't carry.
 */
const applyToLists = (state: SchedulesState, next: Schedule): void => {
  if (next.agent_id) {
    // An edit in All schedules can be the first time the agent's list
    // sees this schedule. Keep its payer context there too.
    state.byAgent[next.agent_id] = upsert(
      state.byAgent[next.agent_id] ?? [],
      next,
      state.all,
    );
    // A save supersedes status events received earlier during an agent load.
    const patches = state.loadsByAgent[next.agent_id]?.patches;
    if (patches) patches[next.id] = next;
  }
  if (state.allLoading)
    state.allChangedSinceRequest.changes.push({ saved: next });
  upsertInAll(state, next);
};

/** Whether a cross-agent load's answer is the latest one's (or none is tracked). */
const isLatestAll = (state: SchedulesState, requestId: string): boolean =>
  state.allRequestId === null || state.allRequestId === requestId;

/** Puts a schedule in the cross-agent list, keeping a listed row's names. */
const upsertInAll = (state: SchedulesState, next: Schedule): void => {
  if (!state.all) return;
  state.all = upsert(state.all, next);
};

/** Changes fields of a schedule in the cross-agent list, if it is listed. */
const patchInAll = (
  state: SchedulesState,
  scheduleId: string,
  patch: SchedulePatch,
): void => {
  const idx = state.all?.findIndex((s) => s.id === scheduleId) ?? -1;
  if (state.all && idx !== -1)
    state.all[idx] = mergeSchedule(state.all[idx], patch);
};

/** Changes fields of a schedule wherever it is listed (an SSE update). */
const patchSchedule = (
  state: SchedulesState,
  scheduleId: string,
  patch: SchedulePatch,
): void => {
  for (const list of Object.values(state.byAgent)) {
    const index = list.findIndex((s) => s.id === scheduleId);
    if (index === -1) continue;
    list[index] = mergeSchedule(list[index], patch);
    break;
  }
  // An event can arrive before the first agent list tells us which one owns it.
  for (const load of Object.values(state.loadsByAgent)) {
    if (load.patches)
      load.patches[scheduleId] = { ...load.patches[scheduleId], ...patch };
  }
  if (state.allLoading) {
    state.allChangedSinceRequest.changes.push({ id: scheduleId, patch });
  }
  patchInAll(state, scheduleId, patch);
};

const schedulesSlice = createSlice({
  name: 'schedules',
  initialState,
  reducers: {
    applyEvent: (
      state,
      action: PayloadAction<{
        type: string;
        scheduleId: string;
        run?: ScheduleRun;
      }>,
    ) => {
      const { scheduleId, run } = action.payload;
      if (run) {
        const existing = state.runsBySchedule[scheduleId] ?? [];
        const idx = existing.findIndex((r) => r.id === run.id);
        if (idx === -1) {
          state.runsBySchedule[scheduleId] = [run, ...existing];
        } else {
          existing[idx] = run;
        }
      }
    },
    // An answer to a load sent before (no request id matches this) is the
    // last account's.
    resetSchedules: () => ({ ...initialState, allRequestId: 'reset' }),
  },
  extraReducers: (builder) => {
    builder
      // Another workspace: its schedules load next; an answer to a load sent
      // before is dropped.
      .addCase(switchWorkspace, () => ({
        ...initialState,
        allRequestId: 'reset',
      }))
      .addCase(loadSchedulesForAgent.pending, (state, action) => {
        state.loadsByAgent[action.meta.arg.agentId] = {
          requestId: action.meta.requestId,
          error: null,
          patches: {},
        };
      })
      .addCase(loadSchedulesForAgent.fulfilled, (state, action) => {
        const load = state.loadsByAgent[action.meta.arg.agentId];
        if (load?.requestId !== action.meta.requestId) return;
        state.byAgent[action.payload.agentId] = action.payload.schedules.map(
          (s) => mergeSchedule(s, load.patches?.[s.id] ?? {}),
        );
        delete load.patches;
        load.error = null;
      })
      .addCase(loadSchedulesForAgent.rejected, (state, action) => {
        const load = state.loadsByAgent[action.meta.arg.agentId];
        if (load?.requestId !== action.meta.requestId) return;
        delete load.patches;
        load.error = action.error.message || 'failed to load schedules';
      })
      .addCase(loadAllSchedules.pending, (state, action) => {
        if (action.meta.arg.token !== state.allToken) state.all = null;
        state.allToken = action.meta.arg.token;
        state.allLoading = true;
        state.allError = false;
        state.allRequestId = action.meta.requestId;
        state.allChangedSinceRequest = { changes: [], deleted: [] };
      })
      .addCase(loadAllSchedules.fulfilled, (state, action) => {
        if (!isLatestAll(state, action.meta.requestId)) return;
        const { changes, deleted } = state.allChangedSinceRequest;
        const gone = new Set(deleted);
        state.all = action.payload.filter((s) => !gone.has(s.id));
        changes.forEach((change) => {
          if (!('saved' in change)) patchInAll(state, change.id, change.patch);
          else if (!gone.has(change.saved.id)) upsertInAll(state, change.saved);
        });
        state.allChangedSinceRequest = { changes: [], deleted: [] };
        state.allLoading = false;
      })
      .addCase(loadAllSchedules.rejected, (state, action) => {
        if (!isLatestAll(state, action.meta.requestId)) return;
        state.allLoading = false;
        state.allError = true;
      })
      // Agentless schedules (``agent_id === null``) have no byAgent home:
      // they are listed only in the cross-agent list.
      .addCase(createSchedule.fulfilled, (state, action) => {
        applyToLists(state, action.payload);
      })
      .addCase(updateSchedule.fulfilled, (state, action) => {
        applyToLists(state, action.payload);
      })
      .addCase(setSchedulePaused.fulfilled, (state, action) => {
        applyToLists(state, action.payload);
      })
      // The answer carries the new payer and its pause state.
      .addCase(takeOverSchedule.fulfilled, (state, action) => {
        applyToLists(state, action.payload);
      })
      .addCase(deleteSchedule.fulfilled, (state, action) => {
        const id = action.payload;
        state.cancelledIds[id] = true;
        Object.keys(state.byAgent).forEach((agentId) => {
          state.byAgent[agentId] = removeFrom(state.byAgent[agentId], id);
        });
        if (state.allLoading) state.allChangedSinceRequest.deleted.push(id);
        if (state.all) state.all = state.all.filter((s) => s.id !== id);
        delete state.runsBySchedule[id];
        delete state.runsEndBySchedule[id];
      })
      .addCase(runScheduleNow.fulfilled, (state, action) => {
        const { scheduleId, run } = action.payload;
        const list = state.runsBySchedule[scheduleId] ?? [];
        state.runsBySchedule[scheduleId] = [run, ...list];
      })
      .addCase(loadRunsForSchedule.fulfilled, (state, action) => {
        const { scheduleId, runs, offset, limit } = action.payload;
        if (offset === 0) {
          state.runsBySchedule[scheduleId] = runs;
        } else {
          // Runs that arrived over SSE shift the window, so an older page
          // can repeat the last rows already listed.
          const list = state.runsBySchedule[scheduleId] ?? [];
          const seen = new Set(list.map((run) => run.id));
          state.runsBySchedule[scheduleId] = [
            ...list,
            ...runs.filter((run) => !seen.has(run.id)),
          ];
        }
        state.runsEndBySchedule[scheduleId] = runs.length < limit;
      })
      // SSE envelopes from scheduler_worker.py; unknown shapes are no-ops.
      .addMatcher(
        (action) => action.type === sseEventReceived.type,
        (state, action: PayloadAction<SSEEvent>) => {
          const envelope = action.payload;
          const payload = (envelope.payload || {}) as Record<string, unknown>;
          const scheduleId = (payload.schedule_id as string | undefined) || '';
          if (!scheduleId) return;
          switch (envelope.type) {
            // A run refused for its payer after it was announced as started
            // is skipped: it didn't run, so the schedule's last run stays.
            case 'schedule.run.skipped': {
              const runId = (payload.run_id as string | undefined) || '';
              if (runId) {
                upsertRunDelta(
                  state,
                  scheduleId,
                  {
                    id: runId,
                    schedule_id: scheduleId,
                    status: 'skipped',
                    error_type:
                      (payload.error_type as ScheduleRun['error_type']) ?? null,
                    error: (payload.error as string | undefined) ?? null,
                    finished_at: envelope.ts ?? null,
                  },
                  envelope.ts,
                );
              }
              break;
            }
            case 'schedule.run.completed':
            case 'schedule.run.failed': {
              const runId = (payload.run_id as string | undefined) || '';
              if (runId) {
                const status =
                  envelope.type === 'schedule.run.completed'
                    ? 'success'
                    : 'failed';
                upsertRunDelta(
                  state,
                  scheduleId,
                  {
                    id: runId,
                    schedule_id: scheduleId,
                    status: status as ScheduleRun['status'],
                    error_type:
                      (payload.error_type as ScheduleRun['error_type']) ?? null,
                    error: (payload.error as string | undefined) ?? null,
                    finished_at: envelope.ts ?? null,
                  },
                  envelope.ts,
                );
              }
              // A workflow waiting for an answer also completes a segment,
              // but the worker only resets the streak once the run succeeds.
              const success =
                envelope.type === 'schedule.run.completed' && !payload.waiting;
              if (envelope.ts || success) {
                patchSchedule(state, scheduleId, {
                  ...(envelope.ts && { last_run_at: envelope.ts }),
                  ...(success && { resetActiveFailures: true }),
                });
              }
              break;
            }
            case 'schedule.autopaused': {
              const count = payload.consecutive_failure_count;
              patchSchedule(state, scheduleId, {
                status: 'paused',
                autopaused: true,
                paused_for: null,
                consecutive_failure_count:
                  typeof count === 'number' &&
                  Number.isSafeInteger(count) &&
                  count > 0
                    ? count
                    : 0,
              });
              break;
            }
            // Schedule-level status transitions. These revoke a stale
            // ``schedule.autopaused`` (resumed/cancelled) or surface a
            // reconciler/once-schedule finish (completed) that the run
            // deltas above don't carry — otherwise the schedule reads
            // 'active' (or 'paused') until a manual refresh.
            case 'schedule.resumed':
            case 'schedule.cancelled':
            case 'schedule.completed': {
              const status: ScheduleStatus =
                envelope.type === 'schedule.resumed'
                  ? 'active'
                  : envelope.type === 'schedule.cancelled'
                    ? 'cancelled'
                    : 'completed';
              if (status === 'cancelled') state.cancelledIds[scheduleId] = true;
              patchSchedule(state, scheduleId, {
                status,
                autopaused: false,
                consecutive_failure_count: 0,
                paused_for: null,
              });
              break;
            }
            case 'schedule.message.appended':
              // Handled by conversationSlice; nothing to mutate here.
              break;
            default:
              break;
          }
        },
      );
  },
});

export const { applyEvent, resetSchedules } = schedulesSlice.actions;
export default schedulesSlice.reducer;

// Shared fallbacks: a fresh [] per call would change identity on every render
// and re-run any effect that depends on the selected list.
const NO_SCHEDULES: Schedule[] = [];
const NO_RUNS: ScheduleRun[] = [];

export const selectSchedulesForAgent = (
  state: { schedules: SchedulesState },
  agentId: string,
): Schedule[] => state.schedules.byAgent[agentId] ?? NO_SCHEDULES;

export const selectSchedulesLoadError = (
  state: { schedules: SchedulesState },
  agentId: string,
): string | null => state.schedules.loadsByAgent[agentId]?.error ?? null;

/**
 * A schedule the store has loaded, from its agent's list or the cross-agent
 * one; undefined while neither has it. When both have it, the newer record
 * wins: each list reloads on its own, so either can hold a stale status.
 */
export const selectScheduleById = (
  state: { schedules: SchedulesState },
  id: string | null,
  agentId?: string | null,
): Schedule | undefined => {
  if (!id) return undefined;
  const own = agentId
    ? state.schedules.byAgent[agentId]?.find((s) => s.id === id)
    : undefined;
  const all = state.schedules.all?.find((s) => s.id === id);
  if (!own || !all) return own ?? all;
  return Date.parse(all.updated_at) > Date.parse(own.updated_at) ? all : own;
};

/** The cross-agent list (null until loaded) and its load state. */
export const selectAllSchedules = (state: {
  schedules: SchedulesState;
}): UserSchedule[] | null => state.schedules.all;

export const selectAllSchedulesLoading = (state: {
  schedules: SchedulesState;
}): boolean => state.schedules.allLoading;

export const selectAllSchedulesError = (state: {
  schedules: SchedulesState;
}): boolean => state.schedules.allError;

export const selectRunsForSchedule = (
  state: { schedules: SchedulesState },
  scheduleId: string,
): ScheduleRun[] => state.schedules.runsBySchedule[scheduleId] ?? NO_RUNS;

/** Whether a schedule's run log has loaded its oldest run. */
export const selectRunsEnd = (
  state: { schedules: SchedulesState },
  scheduleId: string,
): boolean => state.schedules.runsEndBySchedule?.[scheduleId] ?? false;
