import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import ConfirmationModal from '../modals/ConfirmationModal';
import type { Query } from './conversationModels';
import { lastShownIndex } from './shownQueries';
import { needsDecision } from './toolPause';

export type EditConfirmation = {
  confirm: (submit: () => void) => void;
  open: boolean;
};

/**
 * A new message (including an edit) retires the whole paused turn. Hold the
 * send itself so Cancel leaves the composer, its draft and its files intact.
 */
export function useConfirmSkip(queries: Query[], blocked: boolean) {
  const { t } = useTranslation();
  const turn = queries[lastShownIndex(queries)];
  const [pending, setPending] = useState<{
    turn: Query;
    send: () => void;
  } | null>(null);
  // A different chat, an answer in another tab or expiry invalidates the
  // consent prompt. Never apply the old send to a new pause.
  const asking = pending && pending.turn === turn && !blocked;
  if (pending && !asking) setPending(null);

  const confirmSkip = (send: () => void) => {
    if (turn?.tool_calls?.some(needsDecision)) setPending({ turn, send });
    else send();
  };

  const dialog = asking && (
    <ConfirmationModal
      modalState="ACTIVE"
      setModalState={() => setPending(null)}
      message={t('conversation.toolApproval.skipTitle')}
      description={t('conversation.toolApproval.skipWarning')}
      submitLabel={t('conversation.toolApproval.sendAnyway')}
      variant="destructive"
      handleSubmit={pending.send}
    />
  );
  const editConfirmation: EditConfirmation = {
    confirm: confirmSkip,
    open: Boolean(asking),
  };
  return { confirmSkip, dialog, editConfirmation };
}
