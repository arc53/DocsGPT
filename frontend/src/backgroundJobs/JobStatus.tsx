import { useTranslation } from 'react-i18next';
import type { StatusLevel } from '@/components/ui/status-level';
import { StatusTag } from '@/components/ui/status-mark';
import type { BackgroundJobStatus } from '../api/services/backgroundService';

const levels: Record<BackgroundJobStatus, StatusLevel> = {
  working: 'progress',
  completed: 'success',
  failed: 'danger',
  cancelled: 'neutral',
  lost: 'warning',
};

/** Job cards and unfolded wake events use the same status vocabulary. */
export default function JobStatus({
  status,
  waitingForDevice = false,
}: {
  status: string;
  waitingForDevice?: boolean;
}) {
  const { t } = useTranslation();
  if (waitingForDevice)
    return (
      <span data-testid="job-badge-waiting-device">
        <StatusTag
          level="warning"
          label={t('backgroundJobs.card.waitingBadge')}
        />
      </span>
    );
  if (!Object.hasOwn(levels, status)) return null;
  return (
    <StatusTag
      level={levels[status as BackgroundJobStatus]}
      label={t(`backgroundJobs.card.status.${status}`)}
    />
  );
}
