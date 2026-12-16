import type { TFunction } from 'i18next';

import { scheduleStatusLevel } from '@/agents/schedules/scheduleStatusLevel';
import type { StatusLevel } from '@/components/ui/status-level';
import { formatCount } from '../../utils/dateTimeUtils';
import type { CalendarEvent, ScheduleEvent, SyncEvent } from './types';

export type CalendarStatusFields = Pick<
  ScheduleEvent,
  'state' | 'error_type' | 'autopaused' | 'consecutive_failure_count'
>;

/** Keep calendar wording for slots and use the shared run and pause outcomes. */
export function calendarStatus(
  event: CalendarStatusFields,
  t: TFunction,
): { level: StatusLevel; label: string } {
  const { state } = event;
  const { level, key, count } = scheduleStatusLevel(state, event);
  return {
    level: state === 'missed' ? 'warning' : level,
    label:
      state === 'paused' || state === 'failed'
        ? t(key, { count })
        : t(`activity.calendar.state.${state}`),
  };
}

/** An event's name: a schedule's own, or "Daily sync" for a sync batch. */
export function eventTitle(event: CalendarEvent, t: TFunction): string {
  return event.kind === 'sync'
    ? t(`activity.now.syncBatch.${event.frequency}`)
    : (event.name ?? '');
}

/** "3 sources · 1 needs reconnecting": what a sync batch covers. */
export function syncSummary(event: SyncEvent, t: TFunction): string {
  const blocked = event.sources.filter((source) => source.blocked).length;
  const ready = event.sources.length - blocked;
  return [
    t('activity.now.syncSources', {
      count: ready,
      formatted: formatCount(ready),
    }),
    blocked > 0 &&
      t('activity.now.syncBlocked', {
        count: blocked,
        formatted: formatCount(blocked),
      }),
  ]
    .filter(Boolean)
    .join(' · ');
}
