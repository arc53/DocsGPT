import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import {
  formatElapsed,
  formatRunTime,
  formatWait,
  workflowStep,
} from './format';

// English plurals, enough to read what formatWait asks for.
const waitT = ((key: string, values?: { count?: number }) => {
  const unit = key.split('.').at(-1)!;
  if (unit === 'underMinute') return 'under a minute';
  const count = values?.count ?? 0;
  const name = unit.slice(0, -1);
  return `${count} ${name}${count === 1 ? '' : 's'}`;
}) as unknown as TFunction;

const MIN = 60_000;

describe('formatWait', () => {
  it('names the largest unit and the next one, never a zero part', () => {
    expect(formatWait(waitT, 30 * MIN)).toBe('30 minutes');
    expect(formatWait(waitT, 72 * 60 * MIN)).toBe('3 days');
    expect(formatWait(waitT, 90 * MIN)).toBe('1 hour 30 minutes');
    expect(formatWait(waitT, 60 * MIN)).toBe('1 hour');
    expect(formatWait(waitT, (26 * 60 + 5) * MIN)).toBe('1 day 2 hours');
    expect(formatWait(waitT, (48 * 60 + 5) * MIN)).toBe('2 days');
  });

  it('reads a wait under a minute as such, and none as empty', () => {
    expect(formatWait(waitT, 20_000)).toBe('under a minute');
    expect(formatWait(waitT, 0)).toBe('');
    expect(formatWait(waitT, null)).toBe('');
  });
});

const NOW = Date.parse('2026-10-13T14:20:00');

describe('formatElapsed', () => {
  it('reads as a stopwatch', () => {
    expect(formatElapsed('2026-10-13T14:19:18', NOW)).toBe('0:42');
    expect(formatElapsed('2026-10-13T14:16:48', NOW)).toBe('3:12');
    expect(formatElapsed('2026-10-13T13:15:00', NOW)).toBe('1:05:00');
  });

  it('is empty without a start', () => {
    expect(formatElapsed(null, NOW)).toBe('');
  });
});

describe('formatRunTime', () => {
  it('shows only the clock time today', () => {
    expect(formatRunTime('2026-10-13T15:00:00', NOW, 'en-GB')).toBe('15:00');
  });

  it('adds the weekday within a week', () => {
    expect(formatRunTime('2026-10-14T08:00:00', NOW, 'en-GB')).toBe(
      'Wed 08:00',
    );
  });
});

describe('workflowStep', () => {
  const current = { node_id: 'b', title: 'Draft reply', type: 'agent' };

  it('numbers the current step and fills a bar when the count is known', () => {
    expect(workflowStep({ done: 2, total: 5, current })).toEqual({
      step: 3,
      total: 5,
      title: 'Draft reply',
      percent: 40,
    });
  });

  it('has no total or bar when the workflow branches', () => {
    expect(workflowStep({ done: 2, total: null, current })).toEqual({
      step: 3,
      total: null,
      title: 'Draft reply',
      percent: null,
    });
  });

  it('is nothing before the first step starts', () => {
    expect(workflowStep(null)).toBeNull();
    expect(workflowStep({ done: 0, total: 3, current: null })).toBeNull();
  });

  it('drops a blank title', () => {
    expect(
      workflowStep({ done: 0, total: 1, current: { ...current, title: ' ' } })
        ?.title,
    ).toBeNull();
  });
});
