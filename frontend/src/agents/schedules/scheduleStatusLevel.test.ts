import { describe, expect, it } from 'vitest';
import { scheduleStatusLevel } from './scheduleStatusLevel';

describe('scheduleStatusLevel', () => {
  it.each([
    ['active', 'success'],
    ['success', 'success'],
    ['completed', 'success'],
    ['pending', 'progress'],
    ['running', 'progress'],
    ['failed', 'danger'],
    ['timeout', 'danger'],
    ['cancelled', 'neutral'],
    ['paused', 'neutral'],
    ['expired', 'warning'],
    ['denied', 'neutral'],
    ['waiting', 'progress'],
    ['new_state', 'neutral'],
  ])('%s is %s', (status, level) =>
    expect(scheduleStatusLevel(status).level).toBe(level),
  );
  it.each([
    'owner_inactive',
    'payer_left',
    'payer_out_of_allowance',
    'missed',
    'no_payer',
  ])('warns on a %s skip', (error_type) =>
    expect(scheduleStatusLevel('skipped', { error_type }).level).toBe(
      'warning',
    ),
  );
  it.each([
    ['request_denied', 'denied'],
    ['request_cancelled', 'cancelled'],
    ['request_expired', 'expired'],
  ])('matches History for a run that ended with %s', (error_type, status) => {
    expect(scheduleStatusLevel('failed', { error_type })).toEqual(
      scheduleStatusLevel(status, { history: true, error_type }),
    );
  });

  it('uses the stable reason before a legacy error', () => {
    expect(
      scheduleStatusLevel('skipped', {
        error_type: 'overlap',
        error: 'owner_inactive',
      }).level,
    ).toBe('neutral');
    expect(
      scheduleStatusLevel('skipped', { error: 'owner_inactive' }).level,
    ).toBe('warning');
  });
  it('only treats an explicit auto-pause as a failure, without guessing a threshold', () => {
    expect(
      scheduleStatusLevel('paused', { consecutive_failure_count: 9 }).level,
    ).toBe('neutral');
    expect(
      scheduleStatusLevel('paused', {
        autopaused: true,
        consecutive_failure_count: 1,
      }),
    ).toMatchObject({
      level: 'danger',
      key: 'agents.schedules.status.autoPaused',
      count: 1,
    });
    expect(scheduleStatusLevel('paused', { autopaused: true })).toMatchObject({
      level: 'danger',
      key: 'agents.schedules.status.paused',
    });
    expect(
      scheduleStatusLevel('active', { paused_for: { reason: 'no_payer' } }),
    ).toMatchObject({
      level: 'warning',
      key: 'agents.schedules.status.paused',
    });
  });
  it('marks a wait on the reader and only the first answer', () => {
    expect(scheduleStatusLevel('waiting', { you_can_answer: true }).level).toBe(
      'warning',
    );
    expect(scheduleStatusLevel('answered', { firstAnswer: true }).level).toBe(
      'success',
    );
    expect(scheduleStatusLevel('answered', { firstAnswer: false }).level).toBe(
      'neutral',
    );
  });
});
