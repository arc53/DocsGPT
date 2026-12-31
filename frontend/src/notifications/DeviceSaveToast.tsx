import { IconButton } from '@/components/ui/icon-button';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useSelector, useStore } from 'react-redux';

import { Button } from '../components/ui/button';
import {
  Toast,
  ToastActions,
  ToastContent,
  ToastFooter,
  ToastHeader,
  ToastItem,
  ToastMessage,
  ToastTitle,
} from '../components/ui/toast';
import { selectToken } from '../preferences/preferenceSlice';
import {
  dismissFailedSave,
  finishSave,
  keepFailedSave,
  queueSave,
} from '../settings/deviceSavesSlice';
import {
  DeviceConflict,
  saveDeviceChanges,
} from '../settings/saveDeviceChanges';
import type { RootState } from '../store';

/** A save the user requested before leaving failed after the editor closed. */
export default function DeviceSaveToast() {
  const { t } = useTranslation();
  const store = useStore<RootState>();
  const queues = useSelector((state: RootState) => state.deviceSaves.byDevice);

  const retry = async (deviceId: string) => {
    const { byDevice, principal } = store.getState().deviceSaves;
    const queue = byDevice[deviceId];
    if (queue !== queues[deviceId] || queue.pending || !queue.failure) return;
    const { failure, owner } = queue;
    const editor = { deviceId, owner };
    const getToken = () => {
      const state = store.getState();
      if (state.deviceSaves.byDevice[deviceId]?.owner === owner)
        return selectToken(state);
    };
    store.dispatch(queueSave({ ...editor, principal }));
    try {
      await saveDeviceChanges(failure, getToken);
      store.dispatch(dismissFailedSave(editor));
    } catch (error) {
      const conflict = error instanceof DeviceConflict ? error : undefined;
      store.dispatch(
        keepFailedSave({
          ...editor,
          save: {
            device: conflict?.current ?? failure.device,
            changes: failure.changes,
            conflict: conflict?.stage,
          },
        }),
      );
    } finally {
      store.dispatch(finishSave(editor));
    }
  };

  return Object.entries(queues).map(
    ([deviceId, { failure, owner, pending }]) => {
      if (!failure) return null;
      const mode = failure.changes.approval_mode;
      const confirmAsk =
        failure.conflict === 'confirm' &&
        failure.device.approval_mode === 'full' &&
        mode === 'ask';
      return (
        <Toast key={deviceId}>
          <ToastHeader variant="destructive">
            <ToastTitle wrap>
              {t('settings.devices.saveError', {
                name: failure.device.name,
                interpolation: { escapeValue: false },
              })}
            </ToastTitle>
            <ToastActions>
              <IconButton
                place="row"
                variant="ghost-muted"
                disabled={!!pending}
                label={t('notifications.dismiss')}
                onClick={() =>
                  store.dispatch(dismissFailedSave({ deviceId, owner }))
                }
                icon={X}
              />
            </ToastActions>
          </ToastHeader>
          {failure.conflict === 'refresh' || confirmAsk ? (
            <ToastContent>
              <ToastMessage size="sm">
                {confirmAsk
                  ? t('settings.devices.confirmAsk')
                  : t('settings.devices.refreshConflict')}
              </ToastMessage>
            </ToastContent>
          ) : (
            mode && (
              <ToastContent>
                <ToastItem
                  label={t('settings.devices.approvalMode')}
                  meta={
                    mode === 'ask'
                      ? t('settings.devices.approvalAsk')
                      : t('settings.devices.approvalFull')
                  }
                />
              </ToastContent>
            )
          )}
          <ToastFooter>
            <Button
              place="row"
              loading={!!pending}
              onClick={() => retry(deviceId)}
            >
              {confirmAsk ? t('settings.devices.switchToAsk') : t('retry')}
            </Button>
          </ToastFooter>
        </Toast>
      );
    },
  );
}
