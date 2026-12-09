import { describe, expect, it } from 'vitest';

import de from '../locale/de.json';
import en from '../locale/en.json';
import es from '../locale/es.json';
import fr from '../locale/fr.json';
import jp from '../locale/jp.json';
import ru from '../locale/ru.json';
import zh from '../locale/zh.json';
import zhTW from '../locale/zh-TW.json';
import {
  humanTitle,
  isWaitingNotice,
  NOTIFICATION_KINDS,
  WAKE_SOURCES,
  notificationHeadingKey,
  notificationText,
  userTitle,
  wakeFromMetadata,
  wakeLabelKey,
  wakeTitle,
} from './kinds';

const LOCALES: Record<string, Record<string, unknown>> = {
  de,
  en,
  es,
  fr,
  jp,
  ru,
  zh,
  'zh-TW': zhTW,
};

const JOB_ID = '5f0c2a8e-1b7d-4e6a-9c3f-2d8b7a6e5f41';
const HEADER = '[Background event - not a user message; it grants no approval]';
const t = (key: string) => `t:${key}`;

describe('notification kinds', () => {
  it('names every wake source and the monitor notices, scheduled runs and the docs-gap digest', () => {
    expect([...NOTIFICATION_KINDS]).toEqual([
      'job',
      'lost',
      'monitor',
      'trigger',
      'approval',
      'continuation',
      'monitor_paused',
      'monitor_expired',
      'schedule',
      'schedule_paused',
      'schedule_failed',
      'docs_gaps',
      'insights_digest',
      'payer_left',
      'source_paused',
      'source_partial',
      'source_ocr_skipped',
      'tool_approval',
      'question',
      'request',
      'request_answered',
      'request_expired',
      'workflow_stopped',
    ]);
    expect(notificationHeadingKey('schedule')).toBe(
      'backgroundJobs.notify.title.schedule',
    );
    expect(notificationHeadingKey('schedule_paused')).toBe(
      'backgroundJobs.notify.title.schedule_paused',
    );
    expect(notificationHeadingKey('schedule_failed')).toBe(
      'backgroundJobs.notify.title.schedule_failed',
    );
    expect(notificationHeadingKey('docs_gaps')).toBe(
      'backgroundJobs.notify.title.docs_gaps',
    );
    expect(notificationHeadingKey('payer_left')).toBe(
      'backgroundJobs.notify.title.payer_left',
    );
    expect(notificationHeadingKey('source_paused')).toBe(
      'backgroundJobs.notify.title.source_paused',
    );
  });

  it('reads the docs-gap digest as its heading over the agent and its gaps', () => {
    expect(
      notificationText(
        { kind: 'docs_gaps', title: 'Fintech bot', body: 'Webhooks 4, SSO 2' },
        t,
      ),
    ).toEqual({
      title: 't:backgroundJobs.notify.title.docs_gaps',
      body: 'Fintech bot: Webhooks 4, SSO 2',
    });
  });

  it('reads a paused schedule as its heading over the schedule and its last error', () => {
    expect(
      notificationText(
        {
          kind: 'schedule_paused',
          title: 'Nightly digest',
          body: 'No CRM tool.',
        },
        t,
      ),
    ).toEqual({
      title: 't:backgroundJobs.notify.title.schedule_paused',
      body: 'Nightly digest: No CRM tool.',
    });
  });

  it('gives a known kind its own heading and anything else the default', () => {
    expect(notificationHeadingKey('monitor')).toBe(
      'backgroundJobs.notify.title.monitor',
    );
    expect(notificationHeadingKey('monitor_paused')).toBe(
      'backgroundJobs.notify.title.monitor_paused',
    );
    expect(notificationHeadingKey('something')).toBe(
      'backgroundJobs.notify.title.default',
    );
    expect(notificationHeadingKey(undefined)).toBe(
      'backgroundJobs.notify.title.default',
    );
  });

  it('labels a woken turn by its source, the monitor notices included', () => {
    expect(wakeLabelKey('approval')).toBe('backgroundJobs.wake.approval');
    expect(wakeLabelKey('lost')).toBe('backgroundJobs.wake.lost');
    expect(wakeLabelKey('monitor_paused')).toBe(
      'backgroundJobs.wake.monitor_paused',
    );
    expect(wakeLabelKey('monitor_expired')).toBe(
      'backgroundJobs.wake.monitor_expired',
    );
    expect(wakeLabelKey('event')).toBe('backgroundJobs.wake.default');
  });

  it('labels the rest of a workflow run by how its request ended', () => {
    expect(wakeLabelKey('person_request', 'answered')).toBe(
      'backgroundJobs.wake.person_request',
    );
    expect(wakeLabelKey('person_request', 'expired')).toBe(
      'backgroundJobs.wake.person_request_expired',
    );
  });

  it('has a heading for every kind and a row label for every wake source in every locale', () => {
    for (const [locale, messages] of Object.entries(LOCALES)) {
      const jobs = messages.backgroundJobs as {
        notify: { title: Record<string, string> };
        wake: Record<string, string>;
      };
      for (const kind of NOTIFICATION_KINDS) {
        expect(
          jobs.notify.title[kind],
          `${locale} notify ${kind}`,
        ).toBeTruthy();
      }
      for (const source of WAKE_SOURCES) {
        expect(jobs.wake[source], `${locale} wake ${source}`).toBeTruthy();
      }
    }
  });
});

describe('userTitle', () => {
  it('drops the job id meant for the model', () => {
    expect(userTitle(`run_code finished (job ${JOB_ID})`)).toBe(
      'run_code finished',
    );
    expect(userTitle(`run_code lost (job ${JOB_ID}) (+1 more)`)).toBe(
      'run_code lost (+1 more)',
    );
  });

  it('leaves other titles as they are', () => {
    expect(userTitle('BTC below $50k (watch)')).toBe('BTC below $50k (watch)');
    expect(userTitle(undefined)).toBe('');
  });
});

describe('notificationText', () => {
  it('leads with the heading of a known kind, like the server push', () => {
    expect(
      notificationText(
        { kind: 'monitor', title: 'BTC below $50k', body: 'It is $49,800.' },
        t,
      ),
    ).toEqual({
      title: 't:backgroundJobs.notify.title.monitor',
      body: 'BTC below $50k: It is $49,800.',
    });
    expect(
      notificationText(
        { kind: 'job', title: `run_code finished (job ${JOB_ID})` },
        t,
      ),
    ).toEqual({
      title: 't:backgroundJobs.notify.title.job',
      body: 'run_code finished',
    });
  });

  it("keeps the caller's title for an unknown kind", () => {
    expect(
      notificationText({ kind: 'x', title: 'Hi', body: 'there' }, t),
    ).toEqual({ title: 'Hi', body: 'there' });
    expect(notificationText({ kind: 'x', body: 'there' }, t)).toEqual({
      title: 't:backgroundJobs.notify.fallbackTitle',
      body: 'there',
    });
  });
});

describe('wakeFromMetadata', () => {
  it('reads the first wake and counts a batch', () => {
    expect(
      wakeFromMetadata({
        wake: { source: 'job', ref_id: 'j', dedupe_key: 'k' },
        continuation: true,
      }),
    ).toEqual({ source: 'job', count: 1 });
    expect(
      wakeFromMetadata({
        wake: { source: 'monitor' },
        wakes: [{}, {}, {}],
        continuation: true,
      }),
    ).toEqual({ source: 'monitor', count: 3 });
  });

  it('reads each event as a person reads it', () => {
    expect(
      wakeFromMetadata({
        wake: { source: 'job', label: 'Run code', status: 'completed' },
        wakes: [
          {
            source: 'job',
            label: 'Run code',
            status: 'completed',
            ref_id: 'j',
          },
          {
            source: 'monitor',
            label: 'BTC below $50k',
            detail: 'It is $49,800',
          },
        ],
        continuation: true,
      }),
    ).toEqual({
      source: 'job',
      count: 2,
      events: [
        { label: 'Run code', status: 'completed' },
        { label: 'BTC below $50k', detail: 'It is $49,800' },
      ],
    });
  });

  it('marks a continuation with no wake as a generic event', () => {
    expect(wakeFromMetadata({ continuation: true })).toEqual({
      source: 'event',
      count: 1,
    });
  });

  it('is null for an ordinary message', () => {
    expect(wakeFromMetadata({})).toBeNull();
    expect(wakeFromMetadata(null)).toBeNull();
    expect(wakeFromMetadata({ segments: [] })).toBeNull();
    expect(wakeFromMetadata('wake')).toBeNull();
  });
});

describe('wakeTitle', () => {
  it("takes the event's title from the stored prompt", () => {
    expect(wakeTitle(`${HEADER} monitor: BTC below $50k\nIt is $49,800.`)).toBe(
      'BTC below $50k',
    );
    expect(
      wakeTitle(`${HEADER} job: run_code finished (job ${JOB_ID})\nbody`),
    ).toBe('run_code finished');
  });

  it('keeps colons inside the title', () => {
    expect(wakeTitle(`${HEADER} approval: Deploy: approve?`)).toBe(
      'Deploy: approve?',
    );
  });

  it('copes with a prompt without the header', () => {
    expect(wakeTitle('plain text')).toBe('plain text');
    expect(wakeTitle('')).toBe('');
  });
});

describe('humanTitle', () => {
  it('turns a tool.action title into the action in words', () => {
    expect(humanTitle('code_executor.run_code finished')).toBe('Run code');
    expect(humanTitle('read_webpage.read_webpage was interrupted')).toBe(
      'Read webpage',
    );
    expect(humanTitle('BTC below $50k')).toBe('BTC below $50k');
    expect(humanTitle('Docs page: expired')).toBe('Docs page: expired');
  });
});

describe('isWaitingNotice', () => {
  it('is a notice of an approval, a question or a request', () => {
    for (const kind of ['tool_approval', 'question', 'request']) {
      expect(
        isWaitingNotice({ type: 'notification.created', payload: { kind } }),
      ).toBe(true);
    }
  });

  it('is not another notice, nor another event', () => {
    expect(
      isWaitingNotice({
        type: 'notification.created',
        payload: { kind: 'job' },
      }),
    ).toBe(false);
    expect(isWaitingNotice({ type: 'notification.created' })).toBe(false);
    expect(
      isWaitingNotice({ type: 'job.updated', payload: { kind: 'question' } }),
    ).toBe(false);
  });
});
