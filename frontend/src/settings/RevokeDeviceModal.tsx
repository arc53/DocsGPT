import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import devicesService from '../api/services/devicesService';
import ConfirmationModal from '../modals/ConfirmationModal';
import type { ActiveState } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import type { ResourceUsage } from './types';
import { usedByLabels } from './UsedByAgents';

/** A paired tool must revoke the session and pairing along with its tool row. */
export default function RevokeDeviceModal({
  deviceId,
  name,
  usage,
  modalState,
  setModalState,
  onRevoked,
}: {
  deviceId: string;
  name: string;
  usage?: ResourceUsage;
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  onRevoked: () => void;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);

  const revoke = async () => {
    const result = await devicesService.revoke(deviceId, token);
    if (result?.success === false) throw new Error('Failed to revoke device');
    onRevoked();
  };

  return (
    <ConfirmationModal
      message={t('settings.devices.revokeWarning', {
        interpolation: { escapeValue: false },
        name,
      })}
      description={t('settings.devices.revokeConsequence')}
      modalState={modalState}
      setModalState={setModalState}
      handleSubmit={revoke}
      submitLabel={t('settings.devices.revoke')}
      variant="destructive"
    >
      {usedByLabels(t, usage).label || null}
    </ConfirmationModal>
  );
}
