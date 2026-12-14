import { useTranslation } from 'react-i18next';
import { scheduleStatusLevel } from '@/agents/schedules/scheduleStatusLevel';
import { StatusTag } from '@/components/ui/status-mark';
import type { ScheduleEvent } from './types';

export default function CalendarStatus({
  event,
}: {
  event: Pick<ScheduleEvent, 'state' | 'error_type'>;
}) {
  const { t } = useTranslation();
  const { state } = event;
  const level =
    state === 'missed'
      ? 'warning'
      : state === 'planned'
        ? 'neutral'
        : scheduleStatusLevel(state, event).level;
  return (
    <StatusTag level={level} label={t(`activity.calendar.state.${state}`)} />
  );
}
