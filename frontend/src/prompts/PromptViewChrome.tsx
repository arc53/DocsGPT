import { ACTIONS } from '@/components/ui/actions';
import { useTranslation } from 'react-i18next';

import {
  Alert,
  AlertAction,
  AlertDescription,
  AlertTitle,
} from '../components/ui/alert';
import { Button } from '../components/ui/button';
import UnsavedChangesDialog from '../components/UnsavedChangesDialog';
import type { DraftPanelHelpers } from '../drafter/DraftPanel';
import type {
  PromptReview,
  PromptReviewState,
} from '../drafter/usePromptReview';
import type { PromptDetail } from './usePromptDetail';

/** What the leave dialog's Save says when it can't save, by the reason. */
const LEAVE_ERRORS: Record<string, string> = {
  // Another try saves a copy: a save at the same version fails the same.
  conflict: 'settings.prompts.editConflictLeave',
  review: 'settings.prompts.saveBlocked.review',
  name: 'settings.prompts.saveBlocked.name',
  nameExists: 'modals.prompts.nameExists',
  content: 'settings.prompts.saveBlocked.content',
  template: 'modals.prompts.templateBroken',
};

/**
 * Save the open prompt. After a conflict a save at the same version fails
 * the same: it keeps the changes as a new prompt instead.
 */
export const savePrompt = (detail: PromptDetail, { quiet = false } = {}) =>
  detail.save({ quiet, asCopy: detail.conflict });

/**
 * Whether the prompt view's Save is off: nothing to save yet, or the
 * drafter holds the text (`drafterBusy`: a turn running, or a review open,
 * when the text holds only the changes chosen so far and the drawer's
 * Accept all or Discard ends it first).
 */
export const promptSaveDisabled = (
  detail: PromptDetail,
  drafterBusy: boolean,
) => !detail.canSave || drafterBusy;

/**
 * The prompt view's Save on its crumb row: Save as copy after a conflict,
 * else `label` (Save by default).
 */
export function PromptSaveButton({
  detail,
  disabled,
  label,
}: {
  detail: PromptDetail;
  disabled: boolean;
  label?: string;
}) {
  const { t } = useTranslation();
  return (
    <Button
      place="chrome"
      type="button"

      onClick={() => void savePrompt(detail)}
      disabled={disabled}
      loading={detail.saving}
    >
      {detail.conflict
        ? t('settings.prompts.saveAsCopy')
        : (label ?? t('modals.prompts.save'))}
    </Button>
  );
}

/**
 * The notice over an editable prompt whose save was refused over someone's
 * newer edit, with Save as copy; nothing otherwise.
 */
export function PromptConflictNotice({
  detail,
  disabled,
}: {
  detail: PromptDetail;
  disabled: boolean;
}) {
  const { t } = useTranslation();
  if (!detail.conflict || detail.readOnly) return null;
  return (
    <Alert variant="warning" data-slot="prompt-conflict">
      <AlertTitle>{t('settings.prompts.conflict.title')}</AlertTitle>
      <AlertDescription>
        <p>
          {t('settings.prompts.conflict.description')}{' '}
          <AlertAction
            onClick={() => void detail.save({ asCopy: true })}
            disabled={disabled}
          >
            {t('settings.prompts.saveAsCopy')}
          </AlertAction>
        </p>
      </AlertDescription>
    </Alert>
  );
}

/**
 * Leaving a prompt with unsaved changes (UnsavedChangesDialog): Save saves
 * it, as a copy after a conflict. A refused save rejects, so its error stays
 * in the dialog and the view stays. A prompt that can't be saved yet (an
 * open review, no name) rejects with what stops it, which the dialog says.
 *
 * Args:
 *   detail: The open prompt.
 *   reviewing: The drafter's changes are under review in the text.
 *   onClose: Close the dialog (after a save, or on Don't save).
 *   onLeave: Leave the prompt without saving.
 */
export function PromptLeaveDialog({
  detail,
  reviewing,
  onClose,
  onLeave,
}: {
  detail: PromptDetail;
  reviewing: boolean;
  onClose: () => void;
  onLeave: () => void;
}) {
  const { t } = useTranslation();
  return (
    <UnsavedChangesDialog
      name={
        detail.target?.kind === 'edit' ? detail.target.prompt.name : undefined
      }
      submitLabel={
        detail.conflict ? t('settings.prompts.saveAsCopy') : undefined
      }
      onSave={async () => {
        if (reviewing) throw new Error('review');
        if (!detail.canSave) throw new Error(detail.saveBlocker ?? 'failed');
        const result = await savePrompt(detail, { quiet: true });
        if (result !== 'saved') throw new Error(result);
        onClose();
      }}
      error={(reason) =>
        t(
          LEAVE_ERRORS[reason instanceof Error ? reason.message : 'failed'] ??
            'settings.prompts.saveFailed',
        )
      }
      onClose={onClose}
      onLeave={onLeave}
    />
  );
}

/**
 * A prompt review's actions in the drafter drawer: Accept all, Review one
 * by one (until it starts) and Discard. Accept all and Discard close the
 * review, so focus moves on to the drawer's next control (`keepFocus`).
 *
 * Args:
 *   review: The open review.
 *   actions: The review's Accept all, Review one by one and Discard.
 *   keepFocus: The drawer's focus keeper (DraftPanelHelpers).
 */
export function PromptReviewActions({
  review,
  actions,
  keepFocus,
}: {
  review: PromptReview;
  actions: Pick<PromptReviewState, 'acceptAll' | 'reviewOneByOne' | 'discard'>;
  keepFocus: DraftPanelHelpers['keepFocus'];
}) {
  const { t } = useTranslation();
  return (
    <>
      <Button
        place="row"
        type="button"

        onClick={() => keepFocus(actions.acceptAll)}
      >
        {t('drafter.prompt.acceptAll')}
      </Button>
      {review.current === null && (
        <Button
          place="row"
          type="button"
          variant="outline"

          onClick={actions.reviewOneByOne}
        >
          {t('drafter.prompt.reviewOneByOne')}
        </Button>
      )}
      <Button
        place="row"
        type="button"
        variant="ghost-destructive"

        onClick={() => keepFocus(actions.discard)}
      >
        <ACTIONS.discard.icon />
        {t('drafter.prompt.discard')}
      </Button>
    </>
  );
}
