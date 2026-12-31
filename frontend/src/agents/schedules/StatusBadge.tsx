import { useTranslation } from 'react-i18next';

import { StatusTag } from '@/components/ui/status-mark';
import type { HistoryStatus } from '../../activity/historyTypes';
import type { ScheduleRunStatus, ScheduleStatus } from '../types/schedule';
import {
  formatStatusLabel,
  scheduleStatusLevel,
  type ScheduleStatusContext,
} from './scheduleStatusLevel';

export type ScheduleStatusBadgeStatus =
  ScheduleStatus | ScheduleRunStatus | HistoryStatus;

export type ScheduleStatusBadgeProps = {
  status: ScheduleStatusBadgeStatus;
  context?: ScheduleStatusContext;
  /** A request answer, whose label is supplied by the author. */
  label?: string;
  className?: string;
};

/** Readable status in a table cell, row or opening panel. */
export default function ScheduleStatusBadge({
  status,
  context,
  label,
  className,
}: ScheduleStatusBadgeProps) {
  const { t } = useTranslation();
  const { key, level, count } = scheduleStatusLevel(status, context);
  return (
    <StatusTag
      level={level}
      className={className}
      label={
        label ??
        t(key, {
          ...(count === undefined ? {} : { count }),
          defaultValue: formatStatusLabel(status),
        })
      }
    />
  );
}
