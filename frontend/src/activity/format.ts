import type { TFunction } from 'i18next';

import { formatClock, intlLocale } from '../utils/dateTimeUtils';
import type { WorkflowProgress } from './types';

const DAY_MS = 86_400_000;

/**
 * A run time as Activity lists it: the clock time today ("15:00"), with the
 * weekday on another day within a week ("Wed 08:00"), else the date. Times
 * and dates are en-GB (24-hour, DD/MM) in every language, as everywhere in
 * the app; only the weekday's name follows the language.
 *
 * Args:
 *   iso: The time, ISO 8601.
 *   now: The current time in ms (tests).
 *   locale: The language (tests).
 */
export function formatRunTime(
  iso: string | null | undefined,
  now: number = Date.now(),
  locale?: string,
): string {
  if (!iso) return '';
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return '';
  const clock = formatClock(when);
  const today = new Date(now);
  if (when.toDateString() === today.toDateString()) return clock;
  if (Math.abs(when.getTime() - now) < 6 * DAY_MS) {
    const day = new Intl.DateTimeFormat(intlLocale(locale), {
      weekday: 'short',
    }).format(when);
    return `${day} ${clock}`;
  }
  const date = new Intl.DateTimeFormat('en-GB', {
    day: '2-digit',
    month: '2-digit',
  }).format(when);
  return `${date} ${clock}`;
}

/**
 * How long something has run, as a stopwatch: "0:42", "3:12", "1:05:09".
 *
 * Args:
 *   startedIso: When it started, ISO 8601.
 *   now: The current time in ms.
 */
export function formatElapsed(
  startedIso: string | null | undefined,
  now: number = Date.now(),
): string {
  if (!startedIso) return '';
  const started = Date.parse(startedIso);
  if (Number.isNaN(started)) return '';
  const total = Math.max(0, Math.floor((now - started) / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = String(total % 60).padStart(2, '0');
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, '0')}:${seconds}`
    : `${minutes}:${seconds}`;
}

/**
 * How long something waited, coarsely: the largest of days, hours and
 * minutes and the next one when it isn't zero ("3 days", "1 hour 30
 * minutes", "1 day 2 hours"), in the reader's language with its plurals.
 * A wait is a matter of minutes to days, so seconds never show.
 *
 * Args:
 *   t: The translator.
 *   ms: The wait in milliseconds.
 *
 * Returns:
 *   The wait; empty when there is none.
 */
export function formatWait(
  t: TFunction,
  ms: number | null | undefined,
): string {
  if (!ms || ms <= 0) return '';
  const total = Math.round(ms / 60_000);
  if (total < 1) return t('activity.duration.underMinute');
  const parts: [string, number][] = [
    ['days', Math.floor(total / 1440)],
    ['hours', Math.floor((total % 1440) / 60)],
    ['minutes', total % 60],
  ];
  const first = parts.findIndex(([, count]) => count > 0);
  return parts
    .slice(first, first + 2)
    .filter(([, count]) => count > 0)
    .map(([unit, count]) => t(`activity.duration.${unit}`, { count }))
    .join(' ');
}

/**
 * The step a running workflow is on, as Now shows it.
 *
 * Args:
 *   progress: The run's `workflow_progress`.
 *
 * Returns:
 *   The 1-based step, the step count (null when the workflow branches), the
 *   step's title, and how far along it is in percent (only with a count); null
 *   before the first step starts.
 */
export function workflowStep(progress: WorkflowProgress | null | undefined): {
  step: number;
  total: number | null;
  title: string | null;
  percent: number | null;
} | null {
  if (!progress?.current) return null;
  const total = progress.total || null;
  const step = total ? Math.min(progress.done + 1, total) : progress.done + 1;
  return {
    step,
    total,
    title: progress.current.title?.trim() || null,
    percent: total ? Math.round((progress.done / total) * 100) : null,
  };
}
