import { useEffect, useState } from 'react';

/** A timer longer than this fires at once (setTimeout's 32-bit limit). */
const MAX_DELAY = 2_147_483_647;

/**
 * The soonest of `deadlines` still ahead of `now`, in ms; null when none is.
 */
function nextDeadline(
  deadlines: readonly (string | null | undefined)[],
  now: number,
): number | null {
  let next: number | null = null;
  for (const deadline of deadlines) {
    const at = Date.parse(deadline ?? '');
    if (Number.isFinite(at) && at > now && (next === null || at < next))
      next = at;
  }
  return next;
}

/**
 * The current time, read again when the soonest of `deadlines` passes, so a
 * request or a row that expires shows it without a click. One timer, to the
 * nearest deadline ahead, never a tick: a page that waits days re-renders
 * once, when something runs out.
 *
 * Args:
 *   deadlines: ISO times; empty, invalid and past ones are skipped.
 *
 * Returns:
 *   The time in ms, for comparing with the deadlines in render.
 */
export function useDeadlineClock(
  deadlines: readonly (string | null | undefined)[],
): number {
  const [read, setRead] = useState(0);
  const now = Date.now();
  const next = nextDeadline(deadlines, now);
  useEffect(() => {
    if (next === null) return;
    // A little past it, so the re-render finds it gone by. A deadline further
    // off than one timer can wait wakes it early: `read` changes, and the
    // effect sets the next timer from there.
    const delay = Math.min(Math.max(next - Date.now(), 0) + 50, MAX_DELAY);
    const timer = window.setTimeout(() => setRead((n) => n + 1), delay);
    return () => window.clearTimeout(timer);
  }, [next, read]);
  return now;
}
