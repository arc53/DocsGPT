import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import {
  isFirstAnswer,
  requestOrigin,
  requestPath,
  requestStarterLine,
  waitingForLabel,
} from './format';

// The key, then each value it interpolates.
const t = ((key: string, opts?: Record<string, unknown>) =>
  [
    key,
    ...Object.entries(opts ?? {})
      .filter(([k]) => k !== 'interpolation' && k !== 'count')
      .map(([, v]) => String(v)),
  ].join(':')) as unknown as TFunction;

const SOURCE = {
  kind: 'workflow' as const,
  name: 'Refund Desk',
  agent_id: 'a1',
  workflow_id: 'w1',
};

describe('request format', () => {
  it('links to the request in Activity', () => {
    expect(requestPath('7c/1')).toBe('/activity?request=7c%2F1');
  });

  it('names what the run is by its trigger', () => {
    expect(requestOrigin(t, { trigger: 'app', source: SOURCE })).toBe(
      'activity.kind.workflow',
    );
    expect(requestOrigin(t, { trigger: 'schedule', source: SOURCE })).toBe(
      'activity.kind.schedule',
    );
    expect(
      requestOrigin(t, {
        trigger: 'app',
        source: { ...SOURCE, kind: 'agent', workflow_id: null },
      }),
    ).toBe('activity.kind.chat');
  });

  it('says who started the run, or who set the schedule', () => {
    const julia = { user_id: 'julia', label: 'julia@meridian.test' };
    expect(requestStarterLine(t, 'app', julia)).toBe(
      'personRequests.startedBy:julia@meridian.test',
    );
    expect(requestStarterLine(t, 'schedule', julia)).toBe(
      'personRequests.setBy:julia@meridian.test',
    );
    expect(requestStarterLine(t, 'webhook', julia)).toBeNull();
    expect(requestStarterLine(t, 'app', null)).toBeNull();
  });

  it('says who a waiting run waits for', () => {
    const lena = { user_id: 'lena', label: 'lena@meridian.test' };
    const dana = { user_id: 'dana', label: 'dana@meridian.test' };
    expect(
      waitingForLabel(t, {
        mode: 'people',
        role: null,
        asked: [lena],
        count: 1,
      }),
    ).toBe('personRequests.waitingFor:lena@meridian.test');
    expect(
      waitingForLabel(t, {
        mode: 'roles',
        role: 'admin',
        asked: [dana, lena],
        count: 2,
      }),
    ).toBe('personRequests.waitingFor:agents.workflow.askPerson.who.admins');
    expect(
      waitingForLabel(t, {
        mode: 'roles',
        role: 'editor',
        asked: [dana, lena],
        count: 4,
      }),
    ).toBe('personRequests.waitingFor:agents.workflow.askPerson.who.editors');
    expect(
      waitingForLabel(t, {
        mode: 'people',
        role: null,
        asked: [dana, lena],
        count: 3,
      }),
    ).toBe(
      'personRequests.waitingFor:personRequests.andMore:dana@meridian.test:2',
    );
  });

  it('takes the first answer as the positive one', () => {
    const answers = [
      { label: 'Approve', sourceHandle: 'approve' },
      { label: 'Reject', sourceHandle: 'reject' },
    ];
    expect(
      isFirstAnswer({ id: 'approve', label: 'Approve', is_first: true }),
    ).toBe(true);
    expect(
      isFirstAnswer({ id: 'reject', label: 'Reject', is_first: false }),
    ).toBe(false);
    // An older payload without the flag: worked out from the answers.
    expect(isFirstAnswer({ id: 'approve', label: 'Approve' }, answers)).toBe(
      true,
    );
    expect(isFirstAnswer({ id: 'reject', label: 'Reject' }, answers)).toBe(
      false,
    );
    expect(isFirstAnswer(null)).toBe(false);
  });
});
