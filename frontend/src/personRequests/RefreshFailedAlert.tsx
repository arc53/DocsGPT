import { useTranslation } from 'react-i18next';

import { Alert, AlertAction, AlertDescription } from '@/components/ui/alert';

/**
 * A request still shown after reading it again failed: it may be out of
 * date (answered meanwhile, cancelled), with a retry. The panel and the
 * chat's card show it above the request.
 *
 * Args:
 *   onRetry: Reads the request again.
 */
export default function RefreshFailedAlert({
  onRetry,
}: {
  onRetry: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Alert variant="warning">
      <AlertDescription>
        <p>
          {t('personRequests.refreshFailed')}{' '}
          <AlertAction onClick={onRetry}>{t('retry')}</AlertAction>
        </p>
      </AlertDescription>
    </Alert>
  );
}
