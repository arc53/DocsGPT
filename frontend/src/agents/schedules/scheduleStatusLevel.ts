import type { StatusLevel } from '@/components/ui/status-level';

import { isPausedFor, type PausedFor } from '../../payer/types';
import { runReason } from './runReason';

export type ScheduleStatusContext = {
  paused_for?: PausedFor | null;
  autopaused?: boolean;
  consecutive_failure_count?: number;
  error?: string | null;
  error_type?: string | null;
  you_can_answer?: boolean;
  firstAnswer?: boolean;
  history?: boolean;
};

type StatusDescription = { level: StatusLevel; key: string; count?: number };

/** Unrecognized server states still get a readable, neutral label. */
export const formatStatusLabel = (status: string) => {
  const spaced = status.replace(/_/g, ' ');
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
};

/** Shared schedule, run and request meaning. Counts never imply an automatic pause. */
export function scheduleStatusLevel(
  status: string,
  context: ScheduleStatusContext = {},
): StatusDescription {
  const key = context.history
    ? `activity.history.status.${status}`
    : `agents.schedules.status.${status}`;
  switch (status) {
    case 'active':
      if (isPausedFor(context.paused_for))
        return { level: 'warning', key: 'agents.schedules.status.paused' };
      return { level: 'success', key };
    case 'success':
    case 'completed':
      return { level: 'success', key };
    case 'paused': {
      const count = context.consecutive_failure_count;
      if (context.autopaused && count && count > 0)
        return {
          level: 'danger',
          key: 'agents.schedules.status.autoPaused',
          count,
        };
      return { level: context.autopaused ? 'danger' : 'neutral', key };
    }
    case 'skipped':
      return {
        level:
          runReason({ ...context, status }) === 'overlap'
            ? 'neutral'
            : 'warning',
        key,
      };
    case 'failed':
      // History folds these run failures into the person's request outcome.
      switch (context.error_type) {
        case 'request_denied':
          return scheduleStatusLevel('denied', { history: true });
        case 'request_cancelled':
          return scheduleStatusLevel('cancelled', { history: true });
        case 'request_expired':
          return scheduleStatusLevel('expired', { history: true });
        default:
          return { level: 'danger', key };
      }
    case 'timeout':
      return { level: 'danger', key };
    case 'running':
    case 'pending':
      return { level: 'progress', key };
    case 'waiting':
      return {
        level: context.you_can_answer ? 'warning' : 'progress',
        key: 'activity.history.status.waiting',
      };
    case 'expired':
      return { level: 'warning', key: 'activity.history.status.expired' };
    case 'answered':
      return {
        level: context.firstAnswer ? 'success' : 'neutral',
        key: 'activity.history.status.answered',
      };
    case 'denied':
      return { level: 'neutral', key: 'activity.history.status.denied' };
    default:
      return { level: 'neutral', key };
  }
}
