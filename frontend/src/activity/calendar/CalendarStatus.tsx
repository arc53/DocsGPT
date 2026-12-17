import { useTranslation } from 'react-i18next';
import { StatusTag } from '@/components/ui/status-mark';
import { calendarStatus, type CalendarStatusFields } from './labels';

export default function CalendarStatus({
  event,
}: {
  event: CalendarStatusFields;
}) {
  const { t } = useTranslation();
  const { level, label } = calendarStatus(event, t);
  return <StatusTag level={level} label={label} />;
}
