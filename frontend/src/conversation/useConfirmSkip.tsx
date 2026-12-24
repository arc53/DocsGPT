import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import ConfirmationModal from '../modals/ConfirmationModal';
import { selectConversationId } from '../preferences/preferenceSlice';
import type { AppDispatch } from '../store';
import type { Query } from './conversationModels';
import { NOT_PENDING_CODE, reloadAfterRejectedSkip } from './conversationSlice';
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
  const dispatch = useDispatch<AppDispatch>();
  const conversationId = useSelector(selectConversationId);
  const turn = queries[lastShownIndex(queries)];
  const waiting = turn?.tool_calls?.filter(needsDecision);
  // The held send captures this render's deadline before an edit can remove
  // the paused turn. Keep the server's full precision across all its cards.
  const skipPauseExpiresAt = waiting?.find(
    (call) => call.expires_at !== undefined,
  )?.expires_at;
  const [pending, setPending] = useState<{
    turn: Query;
    send: () => void;
  } | null>(null);
  // A different chat, an answer in another tab or expiry invalidates the
  // consent prompt. Never apply the old send to a new pause.
  const asking = pending && pending.turn === turn && !blocked;
  if (pending && !asking) setPending(null);

  const confirmSkip = (send: () => void) => {
    // If recovery failed, Retry must re-read the chat before a new send
    // can be confirmed. The local row hides the pause in the other tab.
    const rejected = queries.find(
      (query) => query.errorCode === NOT_PENDING_CODE,
    );
    if (rejected && conversationId) {
      void dispatch(reloadAfterRejectedSkip(conversationId, rejected.prompt));
      return;
    }
    if (waiting?.length) setPending({ turn, send });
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
  return { confirmSkip, dialog, editConfirmation, skipPauseExpiresAt };
}
