import type { TFunction } from 'i18next';
import type { StatusTagProps } from '@/components/ui/status-mark';
import type { ConnectionStatus, ConnectorCardState } from './types';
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

/** Service tiles share account severity and use the catalog's shorter labels. */
export function serviceStatus(
  t: TFunction,
  state: ConnectorCardState,
): StatusTagProps | undefined {
  switch (state) {
    case 'connected':
    case 'paused':
      return {
        ...connectionStatus(t, state),
        label: t(`settings.connectors.status.${state}`),
      };
    case 'reconnect':
      return connectionStatus(t, 'reconnect_needed');
    case 'needs_setup':
      return {
        level: 'neutral',
        label: t('settings.connectors.status.needsAdminSetup'),
      };
    case 'disabled':
      return {
        level: 'neutral',
        label: t('settings.connectors.status.disabledByAdmin'),
      };
    default:
      return undefined;
  }
}
