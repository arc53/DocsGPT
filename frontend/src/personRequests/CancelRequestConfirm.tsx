import { useTranslation } from 'react-i18next';

import ConfirmationModal from '../modals/ConfirmationModal';
import type { ActiveState } from '../models/misc';
import { NO_ESCAPE, SAID_BY_STATE } from './format';
import type { RequestRefusal } from './usePersonRequest';

/**
 * The one confirmation before a request is cancelled, in the chat card and
 * in the request panel: cancelling stops the run at the step, so it asks
 * first. A refusal that the request's new state already says (answered or
 * expired meanwhile) closes it; any other stays in it as an error.
 *
 * Args:
 *   title: The request's title.
 *   modalState: Whether the dialog is open.
 *   setModalState: Opens or closes it.
 *   onConfirm: Cancels the request; resolves to the refusal, or null.
 */
export default function CancelRequestConfirm({
  title,
  modalState,
  setModalState,
  onConfirm,
}: {
  title: string;
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  onConfirm: () => Promise<RequestRefusal | null>;
}) {
  const { t } = useTranslation();
  const confirm = async () => {
    const result = await onConfirm();
    if (result && !SAID_BY_STATE.has(result.code)) throw result;
  };
  return (
    <ConfirmationModal
      message={t('conversation.personRequest.cancelConfirm', {
        ...NO_ESCAPE,
        title,
      })}
      description={t('conversation.personRequest.cancelConsequence')}
      modalState={modalState}
      setModalState={setModalState}
      submitLabel={t('personRequests.cancel')}
      cancelLabel={t('conversation.personRequest.keepWaiting')}
      variant="destructive"
      handleSubmit={confirm}
      error={(reason) =>
        t(
          `personRequests.errors.${(reason as RequestRefusal | undefined)?.code ?? 'internal_error'}`,
        )
      }
    />
  );
}
