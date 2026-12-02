import { describe, expect, it, vi, afterEach } from 'vitest';

import reducer, {
  sseEventReceived,
  sseLastEventIdReset,
  type SSEEvent,
} from './notificationsSlice';

const baseEvent = (overrides: Partial<SSEEvent> = {}): SSEEvent => ({
  id: 'evt-1',
  type: 'source.ingest.progress',
  ...overrides,
});

const seedState = () => reducer(undefined, { type: '@@INIT' });

afterEach(() => {
  vi.useRealTimers();
});

describe('sseEventReceived', () => {
  it('dedupes by id when the same envelope arrives twice', () => {
    let state = seedState();
    state = reducer(state, sseEventReceived(baseEvent({ id: 'a' })));
    state = reducer(state, sseEventReceived(baseEvent({ id: 'a' })));
    expect(state.recentEvents).toHaveLength(1);
    expect(state.recentEvents[0].id).toBe('a');
  });

  it('does not update lastEventId for envelopes without an id (backlog.truncated)', () => {
    let state = seedState();
    state = reducer(state, sseEventReceived(baseEvent({ id: 'cursor-1' })));
    expect(state.lastEventId).toBe('cursor-1');
    state = reducer(
      state,
      sseEventReceived({ type: 'backlog.truncated' } as SSEEvent),
    );
    expect(state.lastEventId).toBe('cursor-1');
  });

  it('caps recentEvents at 100 entries (oldest evicted)', () => {
    let state = seedState();
    for (let i = 0; i < 105; i += 1) {
      state = reducer(state, sseEventReceived(baseEvent({ id: `e-${i}` })));
    }
    expect(state.recentEvents).toHaveLength(100);
    // Newest first.
    expect(state.recentEvents[0].id).toBe('e-104');
    expect(state.recentEvents[state.recentEvents.length - 1].id).toBe('e-5');
  });
});

describe('sseLastEventIdReset', () => {
  it('clears lastEventId back to null', () => {
    let state = seedState();
    state = reducer(state, sseEventReceived(baseEvent({ id: 'x' })));
    expect(state.lastEventId).toBe('x');
    state = reducer(state, sseLastEventIdReset());
    expect(state.lastEventId).toBeNull();
  });
});
