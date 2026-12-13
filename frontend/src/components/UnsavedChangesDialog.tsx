import { useTranslation } from 'react-i18next';

import { ACTIONS } from '@/components/ui/actions';
import ConfirmationModal from '@/modals/ConfirmationModal';

/**
 * The one question on leaving unsaved work (DESIGN.md › Button › Which
 * look). With `onSave`: "Save changes before leaving?" · Don't save (the
 * red Quiet extra) · Cancel · Save. Without it: "Leave without saving?" ·
 * Cancel · Leave (filled red). It is open while rendered, and stays a
 * centred dialog on phones, opening with focus on Cancel. While Save runs
 * neither other choice can be picked; a refused save stays in the dialog
 * as `error`.
 *
 * Args:
 *   name: The saved name of what is being left, for the description.
 *   onSave: Save and leave; rejects to stay. Absent where saving isn't
 *     possible.
 *   submitLabel: Save's label (Save as copy after a conflict).
 *   error: The error for a refused save, or a function of the rejection.
 *   externalError: A failure from an inline save that also affects this dialog.
 *   onClose: Close the dialog (Cancel, and before leaving).
 *   onLeave: Leave without saving.
 */
export default function UnsavedChangesDialog({
  name,
  onSave,
  submitLabel,
  error,
  externalError,
  onClose,
  onLeave,
}: {
  name?: string;
  onSave?: () => Promise<void>;
  submitLabel?: string;
  error?: string | ((reason: unknown) => string);
  externalError?: string;
  onClose: () => void;
  onLeave: () => void;
}) {
  const { t } = useTranslation();
  const leave = () => {
    onClose();
    onLeave();
  };
  const setModalState = (state: string) => {
    if (state !== 'ACTIVE') onClose();
  };

  if (!onSave)
    return (
      <ConfirmationModal
        message={t('components.unsavedChanges.leaveTitle')}
        description={t('components.unsavedChanges.leaveDescription')}
        modalState="ACTIVE"
        setModalState={setModalState}
        submitLabel={t('components.unsavedChanges.leave')}
        variant="destructive"
        handleSubmit={leave}
      />
    );

  return (
    <ConfirmationModal
      message={t('components.unsavedChanges.saveTitle')}
      description={
        name
          ? t('components.unsavedChanges.saveDescriptionNamed', {
              interpolation: { escapeValue: false },
              name,
            })
          : t('components.unsavedChanges.saveDescription')
      }
      modalState="ACTIVE"
      setModalState={setModalState}
      submitLabel={submitLabel ?? t('components.unsavedChanges.save')}
      handleSubmit={onSave}
      error={error}
      externalError={externalError}
      extra={{
        kind: 'action',
        label: t('components.unsavedChanges.dontSave'),
        icon: ACTIONS.dontSave.icon,
        destructive: true,
        onClick: leave,
      }}
    />
  );
}
