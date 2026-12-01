import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import {
  answeredByReader,
  approvalTitle,
  askedLine,
  askedNames,
  isFirstAnswer,
  requestOrigin,
  requestPath,
  requestStarterLine,
  requestTime,
  waitingForLabel,
} from './format';
import { formatRunTime } from '../activity/format';
import { formatDeadline } from '../utils/dateTimeUtils';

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

  it('lists at most three of the people asked and counts the rest', () => {
    const people = ['a', 'b', 'c', 'd', 'e'].map((name) => ({
      user_id: name,
      label: `${name}@meridian.test`,
    }));
    expect(askedNames(t, people.slice(0, 3), 'en')).toBe(
      'a@meridian.test, b@meridian.test, and c@meridian.test',
    );
    expect(askedNames(t, people.slice(0, 4), 'en')).toBe(
      'a@meridian.test, b@meridian.test, c@meridian.test, and personRequests.morePeople:1',
    );
    expect(askedNames(t, people, 'en')).toBe(
      'a@meridian.test, b@meridian.test, c@meridian.test, and personRequests.morePeople:2',
    );
  });

  it('says who is asked, the first-answer rule only when several are, and a role by its name', () => {
    const lena = { user_id: 'lena', label: 'lena@meridian.test' };
    const dana = { user_id: 'dana', label: 'dana@meridian.test' };
    const team = { id: 't1', name: 'Revenue Ops' };
    const people = { mode: 'people' as const, role: null };
    const admins = { mode: 'roles' as const, role: 'admin' as const };
    // One person: just the name, whether picked or the role's only member.
    expect(
      askedLine(t, { asked: [lena], ask: people, workspace: team }, 'en'),
    ).toBe('personRequests.asked:lena@meridian.test');
    expect(
      askedLine(t, { asked: [lena], ask: admins, workspace: team }, 'en'),
    ).toBe('personRequests.asked:lena@meridian.test');
    expect(
      askedLine(t, { asked: [dana, lena], ask: people, workspace: team }, 'en'),
    ).toBe(
      'personRequests.askedSeveral:dana@meridian.test and lena@meridian.test',
    );
    expect(
      askedLine(t, { asked: [dana, lena], ask: admins, workspace: team }, 'en'),
    ).toBe(
      'personRequests.askedRole:agents.workflow.askPerson.who.admins:Revenue Ops:dana@meridian.test and lena@meridian.test',
    );
    // A role with no team to name reads as the people.
    expect(
      askedLine(
        t,
        {
          asked: [dana, lena],
          ask: admins,
          workspace: { id: null, name: 'Personal' },
        },
        'en',
      ),
    ).toBe(
      'personRequests.askedSeveral:dana@meridian.test and lena@meridian.test',
    );
    expect(
      askedLine(t, { asked: [], ask: people, workspace: team }, 'en'),
    ).toBeNull();
  });

  it('says who else is asked to someone asked, the role as its other members', () => {
    const lena = { user_id: 'lena', label: 'lena@meridian.test' };
    const dana = { user_id: 'dana', label: 'dana@meridian.test' };
    const julia = { user_id: 'julia', label: 'julia@meridian.test' };
    const team = { id: 't1', name: 'Revenue Ops' };
    const asked = [dana, julia, lena];
    expect(
      askedLine(
        t,
        { asked, ask: { mode: 'people', role: null }, workspace: team },
        'en',
        [julia, lena],
      ),
    ).toBe(
      'personRequests.alsoAsked:julia@meridian.test and lena@meridian.test',
    );
    expect(
      askedLine(
        t,
        { asked, ask: { mode: 'roles', role: 'editor' }, workspace: team },
        'en',
        [julia, lena],
      ),
    ).toBe(
      'personRequests.alsoAskedRole:agents.workflow.askPerson.who.editors:Revenue Ops:julia@meridian.test and lena@meridian.test',
    );
    // Only the reader is asked: nobody else to name.
    expect(
      askedLine(
        t,
        { asked: [dana], ask: { mode: 'people', role: null }, workspace: team },
        'en',
        [],
      ),
    ).toBeNull();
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

describe('answeredByReader', () => {
  it('is the reader when answered here or when the ids match, never with no reader id alone', () => {
    const dana = { user_id: 'dana' };
    expect(answeredByReader(dana, 'dana')).toBe(true);
    expect(answeredByReader(dana, 'lena')).toBe(false);
    expect(answeredByReader(dana, undefined)).toBe(false);
    expect(answeredByReader({ user_id: '' }, '')).toBe(false);
    expect(answeredByReader(null, undefined, true)).toBe(true);
  });
});

describe('approvalTitle', () => {
  it('names the tools, or says an action when there are none', () => {
    expect(approvalTitle(t, ['Gmail', 'Slack'], 'en')).toBe(
      'activity.now.approve:Gmail and Slack',
    );
    expect(approvalTitle(t, [], 'en')).toBe('activity.now.approveAction');
    expect(approvalTitle(t, undefined, 'en')).toBe(
      'activity.now.approveAction',
    );
  });
});

describe('requestTime', () => {
  const iso = new Date(Date.now() - 2 * 86_400_000).toISOString();

  it('reads a deadline in full, with its zone', () => {
    expect(requestTime(iso, 'en', 'deadline')).toBe(formatDeadline(iso, 'en'));
  });

  it('reads a moment that happened as Activity lists runs', () => {
    expect(requestTime(iso, 'en')).toBe(formatRunTime(iso, Date.now(), 'en'));
    expect(requestTime(null, 'en')).toBe('');
    expect(requestTime('soon', 'en', 'deadline')).toBe('');
  });
});
