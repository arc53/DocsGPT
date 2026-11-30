import type { TFunction } from 'i18next';

import { askedLabel } from '../agents/workflow/askPersonConfig';
import { formatRunTime } from '../activity/format';
import {
  formatCount,
  formatDeadline,
  intlLocale,
} from '../utils/dateTimeUtils';
import type {
  ChosenAnswer,
  PersonRef,
  PersonRequestTrigger,
  RequestAnswerOption,
  RequestSource,
  WaitingFor,
} from './types';

// Names (emails) and times carry slashes: React escapes on render.
export const NO_ESCAPE = { interpolation: { escapeValue: false } } as const;

/**
 * Refusals a request's own state already says once the refusal moved it on
 * (someone answered first, it expired, it was cancelled).
 */
export const SAID_BY_STATE: ReadonlySet<string> = new Set([
  'already_answered',
  'expired',
  'cancelled',
]);

/**
 * Whether the person looking gave the answer: answered here (which needs no
 * token), or the answerer is the reader. With no reader id (auth off) only
 * an answer given here counts.
 *
 * Args:
 *   answeredBy: Who answered, when known.
 *   readerId: The reader's user id (`readerIdFromToken`), if any.
 *   answeredHere: The reader answered from this view.
 */
export function answeredByReader(
  answeredBy: Pick<PersonRef, 'user_id'> | null | undefined,
  readerId: string | null | undefined,
  answeredHere = false,
): boolean {
  return (
    answeredHere || (Boolean(readerId) && answeredBy?.user_id === readerId)
  );
}

/**
 * A request's time, in the one shape each kind of time takes:
 *
 * - a deadline someone must act before ("Answer by …") reads in full with its
 *   zone (`formatDeadline`): it may be read in another country, and a
 *   weekday alone is ambiguous a week out;
 * - a moment that already happened (asked, answered, cancelled) reads as
 *   Activity lists runs (`formatRunTime`): "14:02" today, "Wed 14:02" this
 *   week, else the date.
 *
 * Args:
 *   iso: The time, as the API sends it.
 *   language: The UI language.
 *   kind: `deadline` or `event` (the default).
 *
 * Returns:
 *   The time; empty when there is none or it doesn't parse.
 */
export function requestTime(
  iso: string | null | undefined,
  language: string,
  kind: 'deadline' | 'event' = 'event',
): string {
  if (!iso || Number.isNaN(Date.parse(iso))) return '';
  return kind === 'deadline'
    ? formatDeadline(iso, intlLocale(language))
    : formatRunTime(iso, Date.now(), language);
}

/** The query parameter that opens a request's panel: `/activity?request=<id>`. */
export const REQUEST_PARAM = 'request';

/**
 * Where a request is answered: Activity › Now with its panel open. The
 * notification url, the toast and the switcher link here.
 *
 * Args:
 *   id: The request id.
 */
export function requestPath(id: string): string {
  return `/activity?${REQUEST_PARAM}=${encodeURIComponent(id)}`;
}

/**
 * What the run is, as a meta line starts: "Workflow", "Scheduled run",
 * "Webhook run", "API"; a run started in the app reads "Workflow" for a
 * workflow's request and "Chat" for an agent's.
 *
 * Args:
 *   t: The translator.
 *   request: Its `trigger` and `source`.
 */
export function requestOrigin(
  t: TFunction,
  request: { trigger?: PersonRequestTrigger | null; source?: RequestSource },
): string {
  switch (request.trigger) {
    case 'schedule':
      return t('activity.kind.schedule');
    case 'webhook':
      return t('activity.kind.webhook');
    case 'api':
      return t('activity.kind.api');
    default:
      return request.source?.kind === 'agent' && !request.source.workflow_id
        ? t('activity.kind.chat')
        : t('activity.kind.workflow');
  }
}

/**
 * Who the run is from: "started by {name}" (the app), "set by {name}" (a
 * schedule); null for a webhook or API run, which nobody started.
 *
 * Args:
 *   t: The translator.
 *   trigger: The request's trigger.
 *   starter: Who started it.
 */
export function requestStarterLine(
  t: TFunction,
  trigger: PersonRequestTrigger | null | undefined,
  starter: PersonRef | null | undefined,
): string | null {
  if (!starter?.label) return null;
  if (trigger === 'schedule')
    return t('personRequests.setBy', { ...NO_ESCAPE, name: starter.label });
  if (trigger === 'webhook' || trigger === 'api') return null;
  return t('personRequests.startedBy', { ...NO_ESCAPE, name: starter.label });
}

/**
 * Who a waiting run waits for: "Waiting for lena@meridian.test", "Waiting for
 * Admins", "Waiting for lena@… and 2 more".
 *
 * Args:
 *   t: The translator.
 *   waiting: The run's `waiting_for`.
 */
export function waitingForLabel(
  t: TFunction,
  waiting: Pick<WaitingFor, 'mode' | 'role' | 'asked' | 'count'>,
): string {
  const first = waiting.asked[0]?.label;
  let name: string;
  if (waiting.count === 1 && first) {
    name = first;
  } else if (waiting.mode === 'roles') {
    name = askedLabel(t, {
      mode: 'roles',
      role: waiting.role === 'editor' ? 'editor' : 'admin',
      people: [],
    });
  } else if (first) {
    const more = Math.max(0, waiting.count - 1);
    name = more
      ? t('personRequests.andMore', {
          ...NO_ESCAPE,
          name: first,
          count: more,
          formatted: formatCount(more),
        })
      : first;
  } else {
    name = askedLabel(t, {
      mode: 'people',
      role: 'admin',
      people: Array.from({ length: waiting.count }, () => ''),
    });
  }
  return t('personRequests.waitingFor', { ...NO_ESCAPE, name });
}

/**
 * A paused tool approval's title: "Approve Gmail and Slack", or "Approve an
 * action" when the turn names no tool. Activity › Now and the "Waiting for
 * you" toast read it the same.
 *
 * Args:
 *   t: The translator.
 *   tools: The tools the turn waits on.
 *   language: The UI language.
 */
export function approvalTitle(
  t: TFunction,
  tools: readonly string[] | null | undefined,
  language: string,
): string {
  if (!tools?.length) return t('activity.now.approveAction');
  return t('activity.now.approve', {
    ...NO_ESCAPE,
    tools: new Intl.ListFormat(intlLocale(language), {
      type: 'conjunction',
    }).format(tools),
  });
}

/**
 * Whether the chosen answer is the request's first, which the app draws as
 * the positive one (answers are free labels): the server's `is_first`, else
 * worked out from the request's answers.
 *
 * Args:
 *   answer: The chosen answer.
 *   answers: The request's answers, when known.
 */
export function isFirstAnswer(
  answer: ChosenAnswer | null | undefined,
  answers?: RequestAnswerOption[],
): boolean {
  if (!answer) return false;
  if (typeof answer.is_first === 'boolean') return answer.is_first;
  return Boolean(answers?.length) && answers?.[0]?.sourceHandle === answer.id;
}
