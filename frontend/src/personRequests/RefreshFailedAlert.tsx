import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Alert, AlertAction, AlertDescription } from '@/components/ui/alert';

/**
 * A request still shown after reading it again failed: it may be out of
 * date (answered meanwhile, cancelled), with a retry that shows `loading`
 * while the read runs. The panel and the chat's card show it above the
 * request.
 *
 * Args:
 *   onRetry: Reads the request again; settles when the read is done.
 */
export default function RefreshFailedAlert({
  onRetry,
}: {
  onRetry: () => Promise<unknown>;
}) {
  const { t } = useTranslation();
  const [retrying, setRetrying] = useState(false);
  const retry = async () => {
    setRetrying(true);
    try {
      await onRetry();
    } catch {
      // The read's own state says it failed (this alert stays); nothing to add.
    } finally {
      setRetrying(false);
    }
  };
  return (
    <Alert variant="warning">
      <AlertDescription>
        <p>
          {t('personRequests.refreshFailed')}{' '}
          <AlertAction loading={retrying} onClick={() => void retry()}>
            {t('retry')}
          </AlertAction>
        </p>
      </AlertDescription>
    </Alert>
  );
}
