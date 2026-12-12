import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import UnsavedChangesDialog from '../../../components/UnsavedChangesDialog';
import { templateBroken } from '../../../prompts/promptTemplate';

export type StepPromptViewOptions = {
  /** The step's own text as the graph holds it. */
  text: string;
  /** The step's title, which the leave dialog names. */
  name?: string;
  /** Put the text on the step (Save, here or in the leave dialog). */
  onSave: (text: string) => void;
  /** The prompt picker's trigger: closing the view hands focus back to it. */
  returnFocusId: string;
};

/**
 * A workflow step's own prompt text, opened in the prompt view as a saved
 * prompt is: a draft of the text that Save puts on the step, and leaving
 * with unsaved text asks first (`renderDialog`). The host draws the view.
 *
 * Args:
 *   options: The step's text and title, how a save puts it on the step,
 *     and where focus goes back on close.
 *
 * Returns:
 *   Whether it is `open` and `dirty`, the `draft` and `setDraft`, whether
 *   it `canSave`, `openView`, `save`, `close`, `leave` (false while it asks
 *   about unsaved text), the view's root `viewRef` and `renderDialog`.
 */
export function useStepPromptView({
  text,
  name,
  onSave,
  returnFocusId,
}: StepPromptViewOptions) {
  const { t } = useTranslation();
  // The text being written; null while the view is closed.
  const [draft, setDraft] = useState<string | null>(null);
  const [leaving, setLeaving] = useState(false);
  // Where the host goes once the view is left: run as it closes, dropped
  // when the user stays.
  const afterLeave = useRef<(() => void) | null>(null);
  useEffect(() => {
    if (!leaving) afterLeave.current = null;
  }, [leaving]);
  const open = draft !== null;
  const dirty = open && draft !== text;
  const canSave = dirty && !templateBroken(draft ?? '');

  // Each opening takes focus to the text when the control that opened it
  // took focus along (the picker's row unmounts as the view replaces it).
  const viewRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const frame = requestAnimationFrame(() => {
      const active = document.activeElement;
      if (active && active !== document.body && active.isConnected) return;
      viewRef.current?.querySelector<HTMLElement>('textarea')?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [open]);

  /** Close the view, then go where the host was going. */
  const close = () => {
    const next = afterLeave.current;
    afterLeave.current = null;
    setDraft(null);
    setLeaving(false);
    next?.();
    // Back where the prompt is picked, with focus there when the button
    // that closed the view took it along.
    requestAnimationFrame(() => {
      const picker = document.getElementById(returnFocusId);
      picker?.scrollIntoView?.({ block: 'center' });
      const active = document.activeElement;
      if (!active || active === document.body || !active.isConnected)
        picker?.focus({ preventScroll: true });
    });
  };

  /** Open the step's text to write. */
  const openView = () => setDraft(text);

  /** Put the draft on the step and close. */
  const save = () => {
    if (draft !== null && draft !== text) onSave(draft);
    close();
  };

  /**
   * Back to the step: unsaved text asks first. Returns whether the view
   * closed (false while it asks).
   *
   * Args:
   *   then: Where the host goes once the view is left: at once, or after
   *     the dialog's Save or Don't save; never when the user stays.
   */
  const leave = (then?: () => void): boolean => {
    afterLeave.current = then ?? null;
    if (dirty) {
      setLeaving(true);
      return false;
    }
    close();
    return true;
  };

  /** The question on leaving with unsaved text; null while none is asked. */
  const renderDialog = () =>
    leaving ? (
      <UnsavedChangesDialog
        name={name}
        onSave={async () => {
          if (draft !== null && templateBroken(draft))
            throw new Error('template');
          save();
        }}
        error={(reason) =>
          t(
            reason instanceof Error && reason.message === 'template'
              ? 'modals.prompts.templateBroken'
              : 'settings.prompts.saveFailed',
          )
        }
        onClose={() => setLeaving(false)}
        onLeave={close}
      />
    ) : null;

  return {
    open,
    dirty,
    draft: draft ?? '',
    setDraft,
    canSave,
    openView,
    save,
    close,
    leave,
    viewRef,
    renderDialog,
  };
}

export type StepPromptViewState = ReturnType<typeof useStepPromptView>;
