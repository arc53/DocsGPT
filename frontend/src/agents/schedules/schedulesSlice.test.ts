import { describe, expect, it, vi } from 'vitest';

const service = vi.hoisted(() => ({ remove: vi.fn(), listForAgent: vi.fn() }));
vi.mock('../../api/services/schedulesService', () => ({ default: service }));

import {
  sseEventReceived,
  type SSEEvent,
} from '../../notifications/notificationsSlice';
import type { Schedule, ScheduleRun } from '../types/schedule';
import reducer, {
  resetSchedules,
  createSchedule,
  applyEvent,
  deleteSchedule,
  loadAllSchedules,
  loadSchedulesForAgent,
  selectAllSchedules,
  setSchedulePaused,
  updateSchedule,
  loadRunsForSchedule,
  RUNS_PAGE_SIZE,
  selectRunsEnd,
  selectRunsForSchedule,
  selectScheduleById,
  selectSchedulesForAgent,
  selectSchedulesLoadError,
  type SchedulesState,
} from './schedulesSlice';

const sampleSchedule = (overrides: Partial<Schedule> = {}): Schedule => ({
  id: 'sched-1',
  user_id: 'alice',
  agent_id: 'agent-1',
  trigger_type: 'recurring',
  instruction: 'do it',
  status: 'active',
  timezone: 'UTC',
  tool_allowlist: [],
  created_via: 'ui',
  consecutive_failure_count: 0,
  created_at: '2026-05-19T12:00:00Z',
  updated_at: '2026-05-19T12:00:00Z',
  ...overrides,
});

const sampleRun = (overrides: Partial<ScheduleRun> = {}): ScheduleRun => ({
  id: 'run-1',
  schedule_id: 'sched-1',
  user_id: 'alice',
  agent_id: 'agent-1',
  status: 'pending',
  scheduled_for: '2026-05-19T12:00:00Z',
  trigger_source: 'cron',
  output_truncated: false,
  prompt_tokens: 0,
  generated_tokens: 0,
  created_at: '2026-05-19T12:00:00Z',
  updated_at: '2026-05-19T12:00:00Z',
  ...overrides,
});

const seedState = () => reducer(undefined, { type: '@@INIT' });

const seedWithSchedule = (): SchedulesState => {
  let state = seedState();
  state = reducer(
    state,
    applyEvent({ type: 'noop', scheduleId: 'sched-1', run: sampleRun() }),
  );
  return {
    ...state,
    byAgent: { 'agent-1': [sampleSchedule()] } as Record<string, Schedule[]>,
  };
};

describe('agent schedule load isolation', () => {
  const a = { agentId: 'agent-1', token: null };
  const b = { agentId: 'agent-2', token: null };

  it('shares the in-flight agent load across replayed cards', async () => {
    const schedules = reducer(
      seedState(),
      loadSchedulesForAgent.pending('first', a),
    );
    const result = await loadSchedulesForAgent({ ...a, replay: true })(
      vi.fn(),
      () => ({ schedules }),
      undefined,
    );
    expect(service.listForAgent).not.toHaveBeenCalled();
    expect(result.meta.requestStatus).toBe('rejected');
  });

  it('keeps a late failure on A from showing an error on B', () => {
    let state = reducer(seedState(), loadSchedulesForAgent.pending('a', a));
    state = reducer(state, loadSchedulesForAgent.pending('b', b));
    state = reducer(
      state,
      loadSchedulesForAgent.fulfilled(
        { agentId: b.agentId, schedules: [] },
        'b',
        b,
      ),
    );
    state = reducer(
      state,
      loadSchedulesForAgent.rejected(new Error('access denied'), 'a', a),
    );

    expect(
      selectSchedulesLoadError({ schedules: state }, b.agentId),
    ).toBeNull();
    expect(selectSchedulesLoadError({ schedules: state }, a.agentId)).toBe(
      'access denied',
    );
    expect(selectSchedulesForAgent({ schedules: state }, b.agentId)).toEqual(
      [],
    );
  });

  it('ignores an older failure after the same agent retries successfully', () => {
    let state = reducer(seedState(), loadSchedulesForAgent.pending('old', a));
    state = reducer(state, loadSchedulesForAgent.pending('new', a));
    state = reducer(
      state,
      loadSchedulesForAgent.fulfilled(
        { agentId: a.agentId, schedules: [sampleSchedule()] },
        'new',
        a,
      ),
    );
    state = reducer(
      state,
      loadSchedulesForAgent.rejected(new Error('old failure'), 'old', a),
    );

    expect(
      selectSchedulesLoadError({ schedules: state }, a.agentId),
    ).toBeNull();
    expect(
      selectSchedulesForAgent({ schedules: state }, a.agentId),
    ).toHaveLength(1);
  });

  it('ignores an older success after the latest request fails', () => {
    let state = reducer(
      seedWithSchedule(),
      loadSchedulesForAgent.pending('old', a),
    );
    state = reducer(state, loadSchedulesForAgent.pending('new', a));
    state = reducer(
      state,
      loadSchedulesForAgent.rejected(new Error('new failure'), 'new', a),
    );
    state = reducer(
      state,
      loadSchedulesForAgent.fulfilled(
        { agentId: a.agentId, schedules: [] },
        'old',
        a,
      ),
    );

    expect(selectSchedulesLoadError({ schedules: state }, a.agentId)).toBe(
      'new failure',
    );
    expect(
      selectSchedulesForAgent({ schedules: state }, a.agentId),
    ).toHaveLength(1);
  });

  it('does not clear another agent error when a different agent starts loading', () => {
    let state = reducer(seedState(), loadSchedulesForAgent.pending('a', a));
    state = reducer(
      state,
      loadSchedulesForAgent.rejected(new Error('access denied'), 'a', a),
    );
    state = reducer(state, loadSchedulesForAgent.pending('b', b));

    expect(selectSchedulesLoadError({ schedules: state }, a.agentId)).toBe(
      'access denied',
    );
    expect(
      selectSchedulesLoadError({ schedules: state }, b.agentId),
    ).toBeNull();
  });

  it('ignores responses from before a reset', () => {
    let state = reducer(seedState(), loadSchedulesForAgent.pending('a', a));
    state = reducer(state, resetSchedules());
    state = reducer(
      state,
      loadSchedulesForAgent.rejected(new Error('old account'), 'a', a),
    );
    state = reducer(
      state,
      loadSchedulesForAgent.fulfilled(
        { agentId: a.agentId, schedules: [sampleSchedule()] },
        'a',
        a,
      ),
    );

    expect(
      selectSchedulesLoadError({ schedules: state }, a.agentId),
    ).toBeNull();
    expect(selectSchedulesForAgent({ schedules: state }, a.agentId)).toEqual(
      [],
    );
  });
});

describe('schedulesSlice SSE event handling', () => {
  it('schedule.run.completed upserts run + bumps last_run_at', () => {
    let state = seedWithSchedule();
    const envelope: SSEEvent = {
      id: 'evt-1',
      ts: '2026-05-19T12:05:00Z',
      type: 'schedule.run.completed',
      payload: {
        run_id: 'run-1',
        schedule_id: 'sched-1',
        status: 'success',
      },
    };
    state = reducer(state, sseEventReceived(envelope));
    const runs = selectRunsForSchedule({ schedules: state }, 'sched-1');
    expect(runs[0].status).toBe('success');
    const schedules = selectSchedulesForAgent({ schedules: state }, 'agent-1');
    expect(schedules[0].last_run_at).toBe('2026-05-19T12:05:00Z');
  });

  it('schedule.run.failed marks the run as failed and carries error_type', () => {
    let state = seedWithSchedule();
    const envelope: SSEEvent = {
      id: 'evt-2',
      ts: '2026-05-19T12:06:00Z',
      type: 'schedule.run.failed',
      payload: {
        run_id: 'run-1',
        schedule_id: 'sched-1',
        error_type: 'agent_error',
        error: 'LLM exploded',
      },
    };
    state = reducer(state, sseEventReceived(envelope));
    const runs = selectRunsForSchedule({ schedules: state }, 'sched-1');
    expect(runs[0].status).toBe('failed');
    expect(runs[0].error_type).toBe('agent_error');
    expect(runs[0].error).toBe('LLM exploded');
  });

  it('schedule.run.skipped marks the run as skipped with its pause reason', () => {
    let state = seedWithSchedule();
    const envelope: SSEEvent = {
      id: 'evt-skip',
      ts: '2026-05-19T12:07:00Z',
      type: 'schedule.run.skipped',
      payload: {
        run_id: 'run-1',
        schedule_id: 'sched-1',
        status: 'skipped',
        error_type: 'payer_out_of_allowance',
        error: 'payer_out_of_allowance',
      },
    };
    state = reducer(state, sseEventReceived(envelope));
    const runs = selectRunsForSchedule({ schedules: state }, 'sched-1');
    expect(runs[0].status).toBe('skipped');
    expect(runs[0].error_type).toBe('payer_out_of_allowance');
    // A skipped run didn't run, so the schedule's last run stays.
    expect(state.byAgent['agent-1'][0].last_run_at).toBeUndefined();
  });

  it('schedule.autopaused flips the schedule status to paused', () => {
    let state = seedWithSchedule();
    const envelope: SSEEvent = {
      id: 'evt-3',
      ts: '2026-05-19T12:07:00Z',
      type: 'schedule.autopaused',
      payload: { schedule_id: 'sched-1' },
    };
    state = reducer(state, sseEventReceived(envelope));
    const schedules = selectSchedulesForAgent({ schedules: state }, 'agent-1');
    expect(schedules[0].status).toBe('paused');
  });

  it('schedule.resumed flips a paused schedule back to active', () => {
    let state = seedState();
    state = {
      ...state,
      byAgent: {
        'agent-1': [sampleSchedule({ status: 'paused' })],
      } as Record<string, Schedule[]>,
    };
    state = reducer(
      state,
      sseEventReceived({
        id: 'evt-r',
        ts: '2026-05-19T12:07:30Z',
        type: 'schedule.resumed',
        payload: { schedule_id: 'sched-1', status: 'active' },
      }),
    );
    const schedules = selectSchedulesForAgent({ schedules: state }, 'agent-1');
    expect(schedules[0].status).toBe('active');
  });

  it('schedule.cancelled and schedule.completed set their terminal status', () => {
    for (const [type, expected] of [
      ['schedule.cancelled', 'cancelled'],
      ['schedule.completed', 'completed'],
    ] as const) {
      let state = seedWithSchedule();
      state = reducer(
        state,
        sseEventReceived({
          id: `evt-${type}`,
          ts: '2026-05-19T12:09:00Z',
          type,
          payload: { schedule_id: 'sched-1', status: expected },
        }),
      );
      const schedules = selectSchedulesForAgent(
        { schedules: state },
        'agent-1',
      );
      expect(schedules[0].status).toBe(expected);
    }
  });

  it('schedule.message.appended is acknowledged without mutating run state', () => {
    let state = seedWithSchedule();
    const envelope: SSEEvent = {
      id: 'evt-4',
      ts: '2026-05-19T12:08:00Z',
      type: 'schedule.message.appended',
      payload: {
        schedule_id: 'sched-1',
        run_id: 'run-1',
        conversation_id: 'conv-1',
        message_id: 'msg-1',
      },
    };
    const before = JSON.stringify(state);
    state = reducer(state, sseEventReceived(envelope));
    expect(JSON.stringify(state)).toBe(before);
  });

  it('ignores envelopes without a schedule_id payload', () => {
    let state = seedWithSchedule();
    const envelope: SSEEvent = {
      id: 'evt-5',
      type: 'schedule.run.completed',
      payload: { run_id: 'run-1' },
    };
    const before = JSON.stringify(state);
    state = reducer(state, sseEventReceived(envelope));
    expect(JSON.stringify(state)).toBe(before);
  });

  it('inserts a stub run row when the envelope arrives before the run log is loaded', () => {
    let state = seedState();
    state = {
      ...state,
      byAgent: { 'agent-1': [sampleSchedule()] } as Record<string, Schedule[]>,
    };
    const envelope: SSEEvent = {
      id: 'evt-6',
      ts: '2026-05-19T12:09:00Z',
      type: 'schedule.run.completed',
      payload: {
        run_id: 'run-new',
        schedule_id: 'sched-1',
      },
    };
    state = reducer(state, sseEventReceived(envelope));
    const runs = selectRunsForSchedule({ schedules: state }, 'sched-1');
    expect(runs[0].id).toBe('run-new');
    expect(runs[0].status).toBe('success');
  });

  it('seeds stub-insert run rows with safe defaults so RunLog never renders NaN', () => {
    let state = seedState();
    state = {
      ...state,
      byAgent: { 'agent-1': [sampleSchedule()] } as Record<string, Schedule[]>,
    };
    const envelope: SSEEvent = {
      id: 'evt-7',
      ts: '2026-05-19T12:10:00Z',
      type: 'schedule.run.completed',
      payload: { run_id: 'run-stub', schedule_id: 'sched-1' },
    };
    state = reducer(state, sseEventReceived(envelope));
    const stub = selectRunsForSchedule({ schedules: state }, 'sched-1')[0];

    expect(stub.prompt_tokens).toBe(0);
    expect(stub.generated_tokens).toBe(0);
    expect(stub.prompt_tokens + stub.generated_tokens).toBe(0);
    expect(Number.isNaN(stub.prompt_tokens + stub.generated_tokens)).toBe(
      false,
    );
    expect(stub.trigger_source).toBe('cron');
    expect(stub.output_truncated).toBe(false);
    expect(stub.scheduled_for).toBe('2026-05-19T12:10:00Z');
    expect(stub.started_at).toBe('2026-05-19T12:10:00Z');
    expect(stub.finished_at).toBe('2026-05-19T12:10:00Z');
    expect(stub.status).toBe('success');
    expect(stub.error).toBeNull();
    expect(stub.error_type).toBeNull();
    // Agentless schedules carry agent_id=null (migration 0011); the stub
    // must mirror that — the empty-string sentinel would fail any
    // type-guarded select on the agent record downstream.
    expect(stub.agent_id).toBeNull();
  });

  it('stub-insert seeds defaults for failed runs too', () => {
    let state = seedState();
    state = {
      ...state,
      byAgent: { 'agent-1': [sampleSchedule()] } as Record<string, Schedule[]>,
    };
    const envelope: SSEEvent = {
      id: 'evt-8',
      ts: '2026-05-19T12:11:00Z',
      type: 'schedule.run.failed',
      payload: {
        run_id: 'run-stub-failed',
        schedule_id: 'sched-1',
        error_type: 'agent_error',
        error: 'boom',
      },
    };
    state = reducer(state, sseEventReceived(envelope));
    const stub = selectRunsForSchedule({ schedules: state }, 'sched-1')[0];
    expect(stub.status).toBe('failed');
    expect(stub.error).toBe('boom');
    expect(stub.error_type).toBe('agent_error');
    expect(stub.prompt_tokens).toBe(0);
    expect(stub.generated_tokens).toBe(0);
    expect(stub.trigger_source).toBe('cron');
  });
});

describe('selectSchedulesForAgent', () => {
  it('returns a stable empty list for an agent that has not loaded', () => {
    // A fresh [] per call re-runs every effect that depends on the list.
    const state = { schedules: reducer(undefined, { type: '@@init' }) };
    expect(selectSchedulesForAgent(state, 'missing')).toBe(
      selectSchedulesForAgent(state, 'missing'),
    );
  });
});

describe('selectScheduleById', () => {
  const withBoth = (own: Schedule, all: Schedule) => {
    const base = reducer(undefined, { type: '@@init' });
    return {
      schedules: {
        ...base,
        byAgent: { 'agent-1': [own] },
        all: [all],
      },
    };
  };

  it('returns the cross-agent record when it is newer', () => {
    const state = withBoth(
      sampleSchedule({ status: 'active' }),
      sampleSchedule({
        status: 'completed',
        updated_at: '2026-05-20T12:00:00Z',
      }),
    );
    expect(selectScheduleById(state, 'sched-1', 'agent-1')?.status).toBe(
      'completed',
    );
  });

  it('returns the agent-list record when it is newer', () => {
    const state = withBoth(
      sampleSchedule({
        status: 'paused',
        updated_at: '2026-05-20T12:00:00Z',
      }),
      sampleSchedule({ status: 'active' }),
    );
    expect(selectScheduleById(state, 'sched-1', 'agent-1')?.status).toBe(
      'paused',
    );
  });
});

describe('loadRunsForSchedule paging', () => {
  const wrap = (schedules: SchedulesState) => ({ schedules });
  const fulfilled = (
    runs: ScheduleRun[],
    offset: number,
    limit = RUNS_PAGE_SIZE,
  ) => ({
    type: loadRunsForSchedule.fulfilled.type,
    payload: { scheduleId: 'sched-1', runs, offset, limit },
  });
  const runs = (from: number, n: number) =>
    Array.from({ length: n }, (_, i) => sampleRun({ id: `run-${from + i}` }));

  it('the first page replaces the list; a full page is not the end', () => {
    const state = reducer(undefined, fulfilled(runs(0, RUNS_PAGE_SIZE), 0));
    expect(state.runsBySchedule['sched-1']).toHaveLength(RUNS_PAGE_SIZE);
    expect(selectRunsEnd(wrap(state), 'sched-1')).toBe(false);
  });

  it('an older page appends, skipping runs already listed', () => {
    let state = reducer(undefined, fulfilled(runs(0, RUNS_PAGE_SIZE), 0));
    // A run that arrived over SSE shifted the window by one.
    state = reducer(
      state,
      fulfilled(runs(RUNS_PAGE_SIZE - 1, 10), RUNS_PAGE_SIZE),
    );
    const ids = state.runsBySchedule['sched-1'].map((r) => r.id);
    expect(ids).toHaveLength(RUNS_PAGE_SIZE + 9);
    expect(new Set(ids).size).toBe(ids.length);
    // Shorter than a page: there are no older runs.
    expect(selectRunsEnd(wrap(state), 'sched-1')).toBe(true);
  });
});

// A refused delete rejects, so the row stays and the confirm shows the error.
describe('deleteSchedule', () => {
  const run = (result: unknown) => {
    service.remove.mockResolvedValue(result);
    const dispatch = vi.fn();
    return deleteSchedule({ id: 'sched-1', token: null })(
      dispatch,
      () => ({}),
      undefined,
    );
  };

  it('fulfils with the id when the server deletes it', async () => {
    const action = await run({ success: true });
    expect(action.type).toBe(deleteSchedule.fulfilled.type);
    expect(action.payload).toBe('sched-1');
  });

  it('rejects when the server refuses the delete', async () => {
    const action = await run({ success: false, error: 'Not allowed' });
    expect(action.type).toBe(deleteSchedule.rejected.type);
  });
});

describe('schedulesSlice cross-agent list', () => {
  const seedAll = (): SchedulesState => {
    const state = seedWithSchedule();
    return reducer(
      state,
      loadAllSchedules.fulfilled(
        [
          { ...sampleSchedule(), agent_name: 'Deal Desk' },
          {
            ...sampleSchedule({ id: 'sched-2', agent_id: null }),
            origin_conversation_name: 'QBR prep',
          },
        ],
        'req',
        { token: null },
      ),
    );
  };

  it('stores the loaded list', () => {
    const state = seedAll();
    expect(selectAllSchedules({ schedules: state })?.map((s) => s.id)).toEqual([
      'sched-1',
      'sched-2',
    ]);
  });

  it('keeps the names when a mutation answers with a bare schedule', () => {
    const state = reducer(
      seedAll(),
      setSchedulePaused.fulfilled(sampleSchedule({ status: 'paused' }), 'req', {
        id: 'sched-1',
        action: 'pause',
        token: null,
      }),
    );
    const row = state.all?.find((s) => s.id === 'sched-1');
    expect(row?.status).toBe('paused');
    expect(row?.agent_name).toBe('Deal Desk');
    expect(state.byAgent['agent-1'][0].status).toBe('paused');
  });

  it('updates an agentless schedule, which has no per-agent list', () => {
    const state = reducer(
      seedAll(),
      setSchedulePaused.fulfilled(
        sampleSchedule({ id: 'sched-2', agent_id: null, status: 'paused' }),
        'req',
        { id: 'sched-2', action: 'pause', token: null },
      ),
    );
    expect(state.all?.find((s) => s.id === 'sched-2')?.status).toBe('paused');
  });

  it('applies SSE status changes to the cross-agent list', () => {
    const state = reducer(
      seedAll(),
      sseEventReceived({
        id: 'evt-9',
        type: 'schedule.autopaused',
        payload: { schedule_id: 'sched-2' },
      } as SSEEvent),
    );
    expect(state.all?.find((s) => s.id === 'sched-2')?.status).toBe('paused');
  });

  describe('while the list is loading', () => {
    const loading = () =>
      reducer(
        seedWithSchedule(),
        loadAllSchedules.pending('load', { token: null }),
      );
    const answer = (requestId = 'load') =>
      loadAllSchedules.fulfilled(
        [{ ...sampleSchedule(), agent_name: 'Deal Desk' }],
        requestId,
        { token: null },
      );

    it('keeps a schedule created meanwhile, which its answer predates', () => {
      let state = reducer(
        loading(),
        createSchedule.fulfilled(sampleSchedule({ id: 'sched-new' }), 'c', {
          agentId: 'agent-1',
          token: null,
        } as never),
      );
      state = reducer(state, answer());
      expect(state.all?.map((s) => s.id)).toEqual(['sched-new', 'sched-1']);
    });

    const completed = sseEventReceived({
      id: 'evt-10',
      type: 'schedule.completed',
      payload: { schedule_id: 'sched-1' },
    } as SSEEvent);

    it('keeps a status event that arrived meanwhile', () => {
      let state = reducer(loading(), completed);
      state = reducer(
        state,
        loadAllSchedules.fulfilled(
          // Read before the schedule completed, after the agent list loaded.
          [sampleSchedule({ updated_at: '2026-05-20T12:00:00Z' })],
          'load',
          { token: null },
        ),
      );
      expect(state.all?.[0].status).toBe('completed');
      expect(
        selectScheduleById({ schedules: state }, 'sched-1', 'agent-1')?.status,
      ).toBe('completed');
    });

    it('replays saves and events in the order they came', () => {
      let state = reducer(
        loading(),
        sseEventReceived({
          id: 'evt-11',
          type: 'schedule.autopaused',
          payload: { schedule_id: 'sched-1' },
        } as SSEEvent),
      );
      state = reducer(
        state,
        setSchedulePaused.fulfilled(sampleSchedule(), 'r', {
          id: 'sched-1',
          action: 'resume',
          token: null,
        }),
      );
      state = reducer(state, answer());
      expect(state.all?.[0].status).toBe('active');
    });

    it('keeps a schedule deleted meanwhile deleted', () => {
      let state = reducer(
        loading(),
        deleteSchedule.fulfilled('sched-1', 'd', {
          id: 'sched-1',
          token: null,
        }),
      );
      state = reducer(state, answer());
      expect(state.all).toEqual([]);
    });

    it("hides the last account's list while another token loads", () => {
      let state = reducer(loading(), answer());
      expect(state.all).toHaveLength(1);
      // The same token reloading keeps the list on screen meanwhile.
      state = reducer(
        state,
        loadAllSchedules.pending('again', { token: null }),
      );
      expect(state.all).toHaveLength(1);
      state = reducer(
        state,
        loadAllSchedules.pending('other', { token: 'other-account' }),
      );
      expect(state.all).toBeNull();
      // A failed load leaves nothing of the last account to show.
      state = reducer(
        state,
        loadAllSchedules.rejected(new Error('down'), 'other', {
          token: 'other-account',
        }),
      );
      expect(state.all).toBeNull();
      expect(state.allError).toBe(true);
    });

    it('drops a load sent before a reset', () => {
      let state = reducer(loading(), resetSchedules());
      state = reducer(state, answer());
      expect(state.all).toBeNull();
    });

    it('applies only the latest load', () => {
      let state = reducer(
        loading(),
        loadAllSchedules.pending('newer', { token: null }),
      );
      state = reducer(
        state,
        loadAllSchedules.fulfilled([], 'newer', { token: null }),
      );
      state = reducer(state, answer('load'));
      expect(state.all).toEqual([]);
    });
  });

  it('keeps a cancelled task known for replay until the store is reset', () => {
    const state = reducer(
      seedAll(),
      deleteSchedule.fulfilled('sched-1', 'd', { id: 'sched-1', token: null }),
    );
    expect(state.cancelledIds['sched-1']).toBe(true);
    expect(reducer(state, resetSchedules()).cancelledIds).toEqual({});
  });

  it('drops a deleted schedule from the cross-agent list', () => {
    const state = reducer(
      seedAll(),
      deleteSchedule.fulfilled('sched-2', 'req', {
        id: 'sched-2',
        token: null,
      }),
    );
    expect(state.all?.map((s) => s.id)).toEqual(['sched-1']);
  });
});

it('keeps pause details across concurrent loads and clears them on resume and completion', () => {
  const agent = { agentId: 'agent-1', token: null };
  let state = reducer(
    seedWithSchedule(),
    loadSchedulesForAgent.pending('one', agent),
  );
  state = reducer(state, loadAllSchedules.pending('all', { token: null }));
  const event = (type: string) =>
    sseEventReceived({
      id: 'event',
      ts: '2026-05-19T12:09:00Z',
      type,
      payload: { schedule_id: 'sched-1', consecutive_failure_count: 7 },
    });
  state = reducer(state, event('schedule.autopaused'));
  state = reducer(
    state,
    loadAllSchedules.fulfilled([sampleSchedule()], 'all', { token: null }),
  );
  state = reducer(
    state,
    loadSchedulesForAgent.fulfilled(
      { agentId: agent.agentId, schedules: [sampleSchedule()] },
      'one',
      agent,
    ),
  );
  for (const s of [state.byAgent[agent.agentId][0], state.all?.[0]])
    expect(s).toMatchObject({
      status: 'paused',
      autopaused: true,
      consecutive_failure_count: 7,
    });
  for (const type of [
    'schedule.resumed',
    'schedule.completed',
    'schedule.cancelled',
  ]) {
    const next = reducer(state, event(type));
    for (const s of [next.byAgent[agent.agentId][0], next.all?.[0]])
      expect(s).toMatchObject({
        autopaused: false,
        consecutive_failure_count: 0,
      });
  }
});

describe('schedule status during saves and reloads', () => {
  const agent = { agentId: 'agent-1', token: null };
  const list = { token: null };
  const seedBoth = (schedule: Schedule): SchedulesState => ({
    ...seedWithSchedule(),
    byAgent: { [agent.agentId]: [schedule] },
    all: [schedule],
  });
  const both = (state: SchedulesState) => [
    state.byAgent[agent.agentId][0],
    state.all?.[0],
  ];

  it('keeps a payer pause omitted from the update response until a transition', () => {
    const paused_for = { reason: 'payer_left' } as const;
    const edited = sampleSchedule({ name: 'Renamed', autopaused: false });
    let state = reducer(
      { ...seedState(), all: [sampleSchedule({ paused_for })] },
      updateSchedule.fulfilled(edited, 'put', {
        id: edited.id,
        payload: { name: 'Renamed' },
        token: null,
      }),
    );
    for (const row of both(state))
      expect(row).toMatchObject({ name: 'Renamed', paused_for });

    state = reducer(
      state,
      setSchedulePaused.fulfilled({ ...edited, status: 'paused' }, 'patch', {
        id: edited.id,
        action: 'pause',
        token: null,
      }),
    );
    for (const row of both(state))
      expect(row).toMatchObject({ status: 'paused', paused_for: null });
  });

  const completed = (waiting = false) =>
    sseEventReceived({
      type: 'schedule.run.completed',
      ts: '2026-12-14T13:00:00Z',
      payload: {
        schedule_id: 'sched-1',
        run_id: 'run-1',
        status: 'success',
        ...(waiting && { waiting: true }),
      },
    });

  it('clears the failure streak of an active schedule only once its run succeeds', () => {
    const schedule = sampleSchedule({ consecutive_failure_count: 2 });
    let state = reducer(seedBoth(schedule), completed(true));
    for (const row of both(state))
      expect(row?.consecutive_failure_count).toBe(2);
    state = reducer(state, completed());
    expect(state.runsBySchedule[schedule.id][0].status).toBe('success');
    for (const row of both(state))
      expect(row?.consecutive_failure_count).toBe(0);
  });

  it.each(['active', 'paused'] as const)(
    'applies a success during the first load only to active schedules (%s)',
    (status) => {
      const schedule = sampleSchedule({
        status,
        autopaused: status === 'paused',
        consecutive_failure_count: 3,
      });
      let state = reducer(
        seedState(),
        loadSchedulesForAgent.pending('agent', agent),
      );
      state = reducer(state, loadAllSchedules.pending('all', list));
      state = reducer(state, completed());
      state = reducer(
        state,
        loadSchedulesForAgent.fulfilled(
          { agentId: agent.agentId, schedules: [schedule] },
          'agent',
          agent,
        ),
      );
      state = reducer(
        state,
        loadAllSchedules.fulfilled([schedule], 'all', list),
      );
      for (const row of both(state))
        expect(row).toMatchObject({
          status,
          autopaused: status === 'paused',
          consecutive_failure_count: status === 'paused' ? 3 : 0,
        });
    },
  );
});
