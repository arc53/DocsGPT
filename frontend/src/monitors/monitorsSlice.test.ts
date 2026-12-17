import { configureStore } from '@reduxjs/toolkit';
import { describe, expect, it, vi } from 'vitest';

const service = vi.hoisted(() => ({ list: vi.fn(), act: vi.fn() }));
vi.mock('../api/services/monitorsService', () => ({ default: service }));

import { sseEventReceived } from '../notifications/notificationsSlice';
import reducer, {
  actOnMonitor,
  linkSecretChanged,
  loadMonitors,
  selectIsWatching,
  selectMonitors,
} from './monitorsSlice';
import { sampleMonitor } from './testing';

const store = () => configureStore({ reducer: { monitors: reducer } });

const updated = (payload: Record<string, unknown>) =>
  sseEventReceived({ type: 'monitor.updated', payload });

describe('monitorsSlice', () => {
  it('loads the list in order', async () => {
    service.list.mockResolvedValue([
      sampleMonitor({ monitor_id: 'b' }),
      sampleMonitor({ monitor_id: 'a' }),
    ]);
    const s = store();
    await s.dispatch(loadMonitors({ token: 't' }));
    expect(selectMonitors(s.getState()).map((m) => m.monitor_id)).toEqual([
      'b',
      'a',
    ]);
    expect(s.getState().monitors.loaded).toBe(true);
  });

  it('applies monitor.updated to a known monitor', async () => {
    service.list.mockResolvedValue([sampleMonitor()]);
    const s = store();
    await s.dispatch(loadMonitors({ token: 't' }));
    s.dispatch(
      updated({
        monitor_id: 'm-1',
        status: 'completed',
        wakes_left: 0,
        last_checked_at: '2026-10-05T13:00:00Z',
        conversation_id: 'c-1',
        check_count: 4,
      }),
    );
    const [monitor] = selectMonitors(s.getState());
    expect(monitor.status).toBe('completed');
    expect(monitor.wakes_left).toBe(0);
    expect(monitor.check_count).toBe(4);
    expect(monitor.description).toBe('ACMEB below $90');
  });

  it('learns about a new monitor from its event, so the chat shows it is watching', () => {
    const s = store();
    expect(selectIsWatching(s.getState(), 'c-9')).toBe(false);
    s.dispatch(
      updated({
        monitor_id: 'new',
        status: 'active',
        wakes_left: 1,
        last_checked_at: null,
        conversation_id: 'c-9',
      }),
    );
    expect(selectIsWatching(s.getState(), 'c-9')).toBe(true);
    s.dispatch(
      updated({
        monitor_id: 'new',
        status: 'cancelled',
        wakes_left: 1,
        last_checked_at: null,
        conversation_id: 'c-9',
      }),
    );
    expect(selectIsWatching(s.getState(), 'c-9')).toBe(false);
  });

  it('merges sparse pause updates, explicit clears and terminal reasons', () => {
    const s = store();
    const current = () => s.getState().monitors.byId['m-1'];
    const event = (fields: Record<string, unknown>) =>
      s.dispatch(
        updated({
          monitor_id: 'm-1',
          wakes_left: 1,
          last_checked_at: null,
          conversation_id: 'c-1',
          status: 'paused',
          ...fields,
        }),
      );
    event({
      paused_kind: 'errors',
      paused_reason: 'repeated errors',
      check_count: 3,
    });
    expect(current().paused_kind).toBe('errors');
    event({ last_error: 'timeout' });
    expect(current().paused_kind).toBe('errors');
    event({ paused_kind: null, paused_reason: null });
    expect(current().paused_kind).toBeNull();
    expect(current().paused_reason).toBeNull();
    event({ paused_kind: 'user', paused_reason: 'paused by the user' });
    event({ status: 'active' });
    expect(current().paused_kind).toBeNull();
    expect(current().paused_reason).toBeNull();
    event({ paused_kind: 'errors', check_count: 2 });
    expect(current().status).toBe('active');
    event({ paused_kind: 'budget' });
    event({ status: 'completed', paused_reason: 'decided' });
    event({ status: 'active' });
    expect(current()).toMatchObject({
      status: 'completed',
      paused_kind: null,
      paused_reason: 'decided',
    });
  });

  it('keeps a live event received during a list load and hydrates its missing details', async () => {
    const s = store();
    service.list.mockResolvedValue([sampleMonitor()]);
    const pending = s.dispatch(loadMonitors({ token: 't' }));
    s.dispatch(
      updated({
        monitor_id: 'm-1',
        status: 'paused',
        paused_kind: 'budget',
        wakes_left: 1,
        last_checked_at: null,
        conversation_id: 'c-1',
      }),
    );
    await pending;
    expect(selectMonitors(s.getState())[0]).toMatchObject({
      description: 'ACMEB below $90',
      status: 'paused',
      paused_kind: 'budget',
    });
  });

  it('does not restore a stale list after a newer request has completed', async () => {
    const s = store();
    const args = { token: 't' };
    s.dispatch(loadMonitors.pending('a', args));
    s.dispatch(loadMonitors.pending('b', args));
    s.dispatch(
      loadMonitors.fulfilled(
        [sampleMonitor({ status: 'completed' })],
        'b',
        args,
      ),
    );
    s.dispatch(loadMonitors.fulfilled([sampleMonitor()], 'a', args));
    expect(selectMonitors(s.getState())[0].status).toBe('completed');
  });
  it('ignores a pause published before a later resume', () => {
    const s = store();
    const payload = {
      monitor_id: 'm-1',
      wakes_left: 1,
      last_checked_at: null,
      conversation_id: 'c-1',
    };
    s.dispatch(
      sseEventReceived({
        type: 'monitor.updated',
        ts: '2026-10-02T12:00:00Z',
        payload: { ...payload, status: 'active' },
      }),
    );
    s.dispatch(
      sseEventReceived({
        type: 'monitor.updated',
        ts: '2026-10-02T11:59:00Z',
        payload: { ...payload, status: 'paused', paused_kind: 'user' },
      }),
    );
    expect(selectMonitors(s.getState())[0].status).toBe('active');
  });

  it('ignores other events and payloads without an id', () => {
    const s = store();
    s.dispatch(sseEventReceived({ type: 'job.updated', payload: {} }));
    s.dispatch(updated({ status: 'active' }));
    expect(selectMonitors(s.getState())).toEqual([]);
  });

  it('stores the monitor an action returns', async () => {
    service.act.mockResolvedValue(sampleMonitor({ status: 'paused' }));
    const s = store();
    await s.dispatch(actOnMonitor({ id: 'm-1', action: 'pause', token: 't' }));
    expect(service.act).toHaveBeenCalledWith('m-1', 'pause', 't');
    expect(selectMonitors(s.getState())[0].status).toBe('paused');
  });

  it('a store without the slice is not watching anything', () => {
    expect(selectIsWatching({}, 'c-1')).toBe(false);
    expect(selectMonitors({})).toEqual([]);
  });

  it('a stale event during first load cannot replace a newer monitor snapshot', () => {
    const s = store();
    const args = { token: 't' };
    s.dispatch(loadMonitors.pending('list', args));
    s.dispatch(
      sseEventReceived({
        type: 'monitor.updated',
        ts: '2026-10-05T12:00:00Z',
        payload: {
          monitor_id: 'm-1',
          conversation_id: 'c-1',
          check_count: 3,
          last_checked_at: '2026-10-05T12:00:00Z',
          wakes_left: 1,
          status: 'active',
          paused_kind: null,
          paused_reason: null,
        },
      }),
    );
    const last = sampleMonitor({
      status: 'paused',
      paused_kind: 'errors',
      paused_reason: 'repeated errors',
      check_count: 4,
      last_checked_at: '2026-10-05T12:15:00Z',
    });
    s.dispatch(loadMonitors.fulfilled([last], 'list', args));
    expect(selectMonitors(s.getState())[0]).toMatchObject({
      status: 'paused',
      check_count: 4,
      paused_reason: 'repeated errors',
    });
  });

  it.each([
    ['expired', 'l', false],
    ['live', 'replacement', false],
    ['live', 'l', true],
  ] as const)(
    'merges only secret metadata for the same live webhook (%s %s)',
    async (state, id, changed) => {
      const link = {
        id: 'l',
        kind: 'webhook' as const,
        state: 'live' as const,
        signature: 'github',
        expires_at: null,
        hit_count: 0,
        max_hits: 10,
        last_hit_at: null,
        revoked: false,
        decided: false,
        has_secret: false,
        secret_exposed: false,
      };
      const s = store();
      const args = { token: 't' };
      service.list.mockResolvedValueOnce([sampleMonitor({ links: [link] })]);
      await s.dispatch(loadMonitors(args));
      s.dispatch(loadMonitors.pending('reload', args));
      s.dispatch(linkSecretChanged({ monitorId: 'm-1' }));
      s.dispatch(linkSecretChanged({ monitorId: 'm-1', exposed: true }));
      const fresh = { ...link, state, id, hit_count: 3 };
      s.dispatch(
        loadMonitors.fulfilled(
          [sampleMonitor({ links: [fresh] })],
          'reload',
          args,
        ),
      );
      expect(selectMonitors(s.getState())[0].links).toEqual([
        { ...fresh, has_secret: changed, secret_exposed: changed },
      ]);
    },
  );

  it.each([
    ['active', 5, 'active', null],
    ['cancelled', 3, 'cancelled', null],
    ['active', undefined, 'paused', 'errors'],
  ] as const)(
    'compares live %s check %s with the list and honors terminal events',
    (status, check_count, expected, reason) => {
      const s = store();
      const args = { token: 't' };
      s.dispatch(loadMonitors.pending('list', args));
      s.dispatch(
        updated({
          monitor_id: 'm-1',
          status,
          check_count,
          last_checked_at: '2026-10-05T12:00:00Z',
          wakes_left: 1,
          paused_reason: null,
          paused_kind: null,
        }),
      );
      const snapshot = sampleMonitor({
        status: 'paused',
        check_count: 4,
        paused_kind: 'errors',
        last_checked_at: '2026-10-05T12:15:00Z',
      });
      s.dispatch(loadMonitors.fulfilled([snapshot], 'list', args));
      expect(selectMonitors(s.getState())[0]).toMatchObject({
        status: expected,
        paused_kind: reason,
      });
    },
  );
});
