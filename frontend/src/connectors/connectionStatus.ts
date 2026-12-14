import type { TFunction } from 'i18next';
import type { StatusTagProps } from '@/components/ui/status-mark';
import type { ConnectionStatus } from './types';
import { connectionNeedsSignIn } from './connectorsSlice';

export function connectionStatus(
  t: TFunction,
  status: ConnectionStatus,
): StatusTagProps {
  if (connectionNeedsSignIn({ status }))
    return {
      level: 'warning',
      label: t('settings.connectors.status.needsReconnecting'),
    };
  return {
    level:
      status === 'connected'
        ? 'success'
        : status === 'disconnected'
          ? 'neutral'
          : 'warning',
    label: t(`settings.connectors.connectionStatus.${status}`),
  };
}
