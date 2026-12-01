import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useDeadlineClock } from './useDeadlineClock';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('useDeadlineClock', () => {
  let container: HTMLDivElement;
  let root: Root;
  let renders = 0;

  function Probe({ deadlines }: { deadlines: (string | null)[] }) {
    const now = useDeadlineClock(deadlines);
    renders += 1;
    const open = deadlines.filter((d) => d && Date.parse(d) > now).length;
    return <span>{open}</span>;
  }

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(Date.parse('2026-11-29T12:00:00Z'));
    renders = 0;
    container = document.createElement('div');
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    vi.useRealTimers();
  });

  it('re-renders once at each deadline, and not in between', async () => {
    const soon = new Date(Date.now() + 60_000).toISOString();
    const later = new Date(Date.now() + 3_600_000).toISOString();
    act(() => root.render(<Probe deadlines={[later, null, soon]} />));
    expect(container.textContent).toBe('2');
    const before = renders;
    await act(async () => vi.advanceTimersByTime(59_000));
    expect(renders).toBe(before);
    await act(async () => vi.advanceTimersByTime(2_000));
    expect(container.textContent).toBe('1');
    expect(renders).toBe(before + 1);
    await act(async () => vi.advanceTimersByTime(3_600_000));
    expect(container.textContent).toBe('0');
    expect(renders).toBe(before + 2);
  });

  it('waits out a deadline further off than one timer can', async () => {
    const day = 24 * 3_600_000;
    const month = new Date(Date.now() + 30 * day).toISOString();
    act(() => root.render(<Probe deadlines={[month]} />));
    expect(container.textContent).toBe('1');
    // The first timer stops at about 24.8 days; another one is set from there.
    await act(async () => vi.advanceTimersByTime(25 * day));
    expect(container.textContent).toBe('1');
    await act(async () => vi.advanceTimersByTime(5 * day + 1_000));
    expect(container.textContent).toBe('0');
  });

  it('sets no timer when every deadline is past', () => {
    const spy = vi.spyOn(window, 'setTimeout');
    act(() =>
      root.render(<Probe deadlines={['2020-01-01T00:00:00Z', 'nope']} />),
    );
    expect(spy).not.toHaveBeenCalled();
    spy.mockRestore();
  });
});
