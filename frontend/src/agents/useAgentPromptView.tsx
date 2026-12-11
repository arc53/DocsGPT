import {
  type ComponentProps,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';

import type { PromptEdit } from '../drafter/promptDraft';
import {
  type DraftedFields,
  useDraftedFields,
} from '../drafter/useDraftedFields';
import { usePromptReview } from '../drafter/usePromptReview';
import { WandButton } from '../drafter/WandButton';
import type { Prompt } from '../models/misc';
import { type PromptViewSaved, usePromptView } from '../prompts/usePromptView';
import { can } from '../utils/accessUtils';
import type {
  AgentDraftField,
  AgentDraftForm,
  PromptDraft,
} from './agentDraft';
import { cleanStarters } from './starters';

type AgentPromptViewOptions = {
  /** The listed prompts (the pickers' list). */
  prompts: Prompt[];
  /** The form's Prompt picker: the view hands focus back to it. */
  pickerId: string;
  /** The form now. */
  getForm: () => AgentDraftForm;
  /** The form's Drafted marks: Use this prompt marks the prompt it sets. */
  drafted: DraftedFields<AgentDraftField>;
  /** Write one form field (the prompt a save sets). */
  writeField: (field: AgentDraftField, value: unknown) => void;
  /** Add a message of the client's to the drawer. */
  addMessage: (text: string) => void;
  /** Open the drawer (improving a copy of a prompt). */
  openDrafter: () => void;
};

/** What the view's crumb row needs from the form when it draws. */
type PromptViewRender = {
  /** The crumb back to the form: the agent's name. */
  parentLabel: string;
  /** A drafter turn runs: the text is locked and Save waits. */
  streaming: boolean;
  /** The toolbar's wand, with its toggle; null while the drafter is off. */
  wand: {
    props: Omit<ComponentProps<typeof WandButton>, 'onClick'>;
    toggle: () => void;
  } | null;
};

/**
 * The agent form's prompt view: a prompt shown in place of the form, the
 * form kept as it is under it. The drafter opens a prompt it wrote there
 * (`drafter`: Use this prompt saves it and sets it on the agent), and its
 * changes to a saved prompt as a review; the picker's Add prompt and each
 * row's Edit or View open one too (`picker`: Save). A history entry makes
 * browser Back return to the form. The drafter's parts sit on
 * `usePromptView`, which a host without the drafter uses on its own.
 *
 * Args:
 *   options: The listed prompts, the form's picker, and what the view
 *     reads and writes on the form and the drawer.
 *
 * Returns:
 *   Whether it is `open` (and `dirty`); the prompt the drafter reads
 *   (`draft`) and the one it wrote that waits unused (`parked`); `used`
 *   after Use this prompt; the `review` of changes and whether changes
 *   wait for the text (`editsPending`); what the drafter does with it
 *   (`markSent`, `showWritten`, `showEdits`, `fitting`, `dropDraft`,
 *   `reopenDraft`, `forget`); the picker's `openPicker` and `addPicker`;
 *   `leave`; and `render` for the view with its leave `dialog`.
 */
export function useAgentPromptView({
  prompts,
  pickerId,
  getForm,
  drafted,
  writeField,
  addMessage,
  openDrafter,
}: AgentPromptViewOptions) {
  const { t } = useTranslation();

  const [promptOrigin, setPromptOrigin] = useState<'drafter' | 'picker'>(
    'picker',
  );
  // The prompt the drafter wrote and the user hasn't used or turned down
  // yet: kept while the view is closed, so the drawer can open it again.
  const [promptDraft, setPromptDraft] = useState<PromptDraft | null>(null);
  // The prompt Use this prompt saved, with its text: a later draft while the
  // agent still uses it updates it instead of creating another.
  const usedPromptRef = useRef<{ prompt: Prompt; content: string } | null>(
    null,
  );
  // Use this prompt went through and nothing was sent since: the drawer
  // ends that turn with what it set and the step's Next.
  const [promptUsed, setPromptUsed] = useState(false);
  // The callbacks below run on events, after this render has defined what
  // they read (the review, the Drafted marks, the drafter's prompt).
  const promptView = usePromptView({
    prompts,
    returnFocusId: pickerId,
    history: true,
    getPickedId: () => getForm().prompt,
    onSaved: (saved) => handlePromptSaved(saved),
    onClose: () => promptReview.clear(),
    // Back to the form: the drafter's prompt stays in the step unsaved (an
    // update of the prompt Use this prompt saved keeps its id); unsaved
    // text of the picker's asks first.
    onLeave: () => {
      if (promptOrigin !== 'drafter') return false;
      setPromptDraft(draftOfPrompt ?? promptValues);
      return true;
    },
  });
  const { detail: promptDetail, close: closePromptView } = promptView;
  const promptViewOpen = promptView.open;
  const promptValues = useMemo(
    () => ({ name: promptDetail.name, content: promptDetail.content }),
    [promptDetail.name, promptDetail.content],
  );
  const { setName: setPromptName, setContent: setPromptContent } = promptDetail;
  const promptDrafted = useDraftedFields<'name' | 'content'>(
    promptValues,
    (field, previous) =>
      (field === 'name' ? setPromptName : setPromptContent)(
        typeof previous === 'string' ? previous : '',
      ),
  );
  // The drafter's changes to a saved prompt, under review in the view.
  const promptReview = usePromptReview(setPromptContent, promptDrafted);
  // The prompt text the drafter reads: the open view's once loaded, with the
  // id of the saved prompt it shows (opened from a picker row, it needn't be
  // the agent's), else the drafter's unused prompt.
  const viewTargetId =
    promptDetail.target?.kind === 'edit' ? promptDetail.target.prompt.id : null;
  const draftOfPrompt: PromptDraft | null =
    promptViewOpen && promptDetail.status === 'ready'
      ? viewTargetId
        ? { ...promptValues, id: viewTargetId }
        : promptValues
      : promptDraft;

  /** Open a prompt from the picker: to edit, or to read when the role can't. */
  const openPickerPrompt = (prompt: Prompt) => {
    setPromptOrigin('picker');
    promptDrafted.clear();
    promptView.openPrompt(prompt);
  };
  /** The picker's Add prompt. */
  const addPickerPrompt = () => {
    setPromptOrigin('picker');
    promptDrafted.clear();
    promptView.addPrompt();
  };
  /** A copy of a prompt the caller can't change, with the drawer open on it. */
  const improvePromptCopy = (prompt: Prompt) => {
    setPromptOrigin('picker');
    promptDrafted.clear();
    openDrafter();
    void promptDetail.duplicate(prompt, { draft: true });
  };

  /**
   * Which prompt the open view shows, so a turn's answer can tell it is
   * still the one the turn read: the drafter's own (new, or the update of
   * the prompt it used), a saved prompt, or one opening of a new prompt.
   */
  const promptViewIdentity = (): string | null => {
    if (!promptDetail.target) return null;
    if (promptOrigin === 'drafter') return 'drafter';
    return promptDetail.target.kind === 'edit'
      ? `edit:${promptDetail.target.prompt.id}`
      : `new:${promptDetail.key}`;
  };
  // The prompt the running turn read (its prompt_draft): the open view's
  // once loaded, else the drafter's own.
  const sentPromptRef = useRef<string | null>('drafter');

  /**
   * Put a prompt the drafter wrote in the view: into the open one when it
   * is still the prompt the turn read (a saved prompt opened from the
   * picker keeps its name), or a new view, which updates the prompt this
   * conversation already used while the agent still has it. A prompt the
   * caller can only read is never written into (it has no Save): the new
   * view takes its place. Another prompt opened since, with unsaved text,
   * stays: the written one waits in the step. Each changed field is marked
   * Drafted with undo.
   */
  const showWrittenPrompt = (written: PromptDraft) => {
    if (
      promptViewOpen &&
      !promptDetail.readOnly &&
      promptViewIdentity() === sentPromptRef.current
    ) {
      const keepsName =
        promptOrigin === 'picker' && promptDetail.target?.kind === 'edit';
      if (!keepsName && written.name && written.name !== promptDetail.name) {
        promptDrafted.mark('name', promptDetail.name, written.name);
        setPromptName(written.name);
      }
      if (written.content !== promptDetail.content) {
        promptDrafted.mark('content', promptDetail.content, written.content);
        setPromptContent(written.content);
      }
      return;
    }
    if (promptViewOpen && promptOrigin === 'picker' && promptDetail.dirty) {
      setPromptDraft(written);
      return;
    }
    const used = usedPromptRef.current;
    const updates = used && getForm().prompt === used.prompt.id ? used : null;
    const previous =
      promptDraft ??
      (updates
        ? { name: updates.prompt.name, content: updates.content }
        : { name: '', content: '' });
    setPromptOrigin('drafter');
    promptDetail.openWith(written, updates?.prompt);
    if (written.name !== previous.name)
      promptDrafted.mark('name', previous.name, written.name);
    if (written.content !== previous.content)
      promptDrafted.mark('content', previous.content, written.content);
    setPromptDraft(written);
  };

  // Changes to a saved prompt wait for its text when the view loads it
  // (`raw`: the proposal they came in).
  const [pendingEdits, setPendingEdits] = useState<{
    raw: object;
    id: string;
    edits: PromptEdit[];
  } | null>(null);
  // How many of a proposal's changes fit the text, for its summary.
  const fittingRef = useRef(new WeakMap<object, number>());
  /**
   * Review the drafter's changes on the open prompt's text, those that fit
   * it as the server reads it; the characters outside a change stay.
   */
  const reviewPromptEdits = (raw: object, edits: PromptEdit[]) => {
    const fitting = promptReview.start(edits, promptDetail.content);
    fittingRef.current.set(raw, fitting);
    if (fitting === 0) addMessage(t('drafter.agent.prompt.editsStale'));
  };
  // They belong to that opening: a view closed or showing another prompt
  // drops them, so opening the prompt later shows no stale review. A load
  // error keeps them for the view's Retry.
  useEffect(() => {
    if (!pendingEdits) return;
    if (viewTargetId !== pendingEdits.id) setPendingEdits(null);
    else if (promptDetail.status === 'ready') {
      setPendingEdits(null);
      reviewPromptEdits(pendingEdits.raw, pendingEdits.edits);
    }
  }, [pendingEdits, promptDetail.status, promptDetail.key, viewTargetId]);

  /**
   * Show the drafter's changes to the agent's own saved prompt: in its view
   * when that is open, else it opens (loading its saved text and version)
   * and the review starts once the text is in. The drawer stays the
   * agent's; nothing is saved until the view's Save.
   */
  const showPromptEdits = (raw: object, id: string, edits: PromptEdit[]) => {
    if (viewTargetId === id && promptDetail.status === 'ready') {
      reviewPromptEdits(raw, edits);
      return;
    }
    const prompt = prompts.find((item) => item.id === id);
    if (!prompt) {
      addMessage(t('drafter.agent.prompt.editsStale'));
      return;
    }
    setPendingEdits({ raw, id, edits });
    setPromptOrigin('picker');
    promptDrafted.clear();
    promptView.openPrompt(prompt);
  };

  /** Turn the drafter's unused prompt down: the agent keeps its prompt. */
  const dropPromptDraft = () => {
    if (promptViewOpen && promptOrigin === 'drafter') closePromptView();
    setPromptDraft(null);
    promptDrafted.clear();
  };

  /** Open the drafter's unused prompt again (the drawer's Open prompt). */
  const reopenPromptDraft = () => {
    if (!promptDraft) return;
    const used = usedPromptRef.current;
    setPromptOrigin('drafter');
    promptDetail.openWith(
      promptDraft,
      used && getForm().prompt === used.prompt.id ? used.prompt : undefined,
    );
  };

  /**
   * A save in the view went through (the pickers' list has it already, and
   * the view closes after this). The drafter's prompt is set on the agent
   * (marked Drafted, undo puts the old one back) and the drawer says so; a
   * prompt added from the picker is picked.
   */
  const handlePromptSaved = ({
    id,
    name,
    created,
    listed,
  }: PromptViewSaved) => {
    if (promptOrigin === 'drafter') {
      usedPromptRef.current = {
        prompt: listed ? { ...listed, name } : { id, name, type: 'private' },
        content: promptDetail.content,
      };
      const previous = getForm().prompt;
      if (previous !== id) {
        writeField('prompt', id);
        drafted.mark('prompt', previous, id);
      }
      setPromptDraft(null);
      setPromptUsed(true);
      const starters = drafted.isDrafted('starters')
        ? cleanStarters(getForm().starters).length
        : 0;
      addMessage(
        starters > 0
          ? t('drafter.agent.prompt.saved', { count: starters })
          : t('drafter.agent.prompt.savedOnly'),
      );
    } else if (created) writeField('prompt', id);
    promptDrafted.clear();
  };

  /** The view in place of the form; null while none is open. */
  const render = ({ parentLabel, streaming, wand }: PromptViewRender) => {
    const view = promptDetail.target;
    if (!view) return null;
    const saved = view.kind === 'edit' ? view.prompt : null;
    // A prompt the caller can't change is improved as a copy, when they may
    // copy it.
    const improvable =
      !promptDetail.readOnly || (!!saved && can(saved, 'duplicate'));
    const fromDrafter = promptOrigin === 'drafter';
    return promptView.render({
      parentLabel,
      // The drafter's own prompt is new until Use this prompt saves it.
      label:
        fromDrafter && !saved ? t('drafter.agent.prompt.newPrompt') : undefined,
      byline: fromDrafter ? null : undefined,
      actions:
        wand && improvable ? (
          <WandButton
            {...wand.props}
            open={promptDetail.readOnly ? undefined : wand.props.open}
            onClick={() =>
              // A prompt the caller can't change is improved as a copy.
              promptDetail.readOnly && saved
                ? improvePromptCopy(saved)
                : wand.toggle()
            }
          />
        ) : null,
      saveLabel: fromDrafter ? t('drafter.agent.prompt.use') : undefined,
      busy: streaming || promptReview.review !== null,
      locked: streaming,
      editor: {
        review: promptReview.review,
        onDecide: promptReview.decide,
        draftedName: {
          drafted: promptDrafted.isDrafted('name'),
          onUndo: () => promptDrafted.undo('name'),
        },
        draftedContent: {
          drafted: promptDrafted.isDrafted('content'),
          onUndo: () => promptDrafted.undo('content'),
        },
      },
      idPrefix: 'agent-prompt',
    });
  };

  return {
    open: promptViewOpen,
    /** The open view has unsaved text. */
    dirty: promptView.dirty,
    /** The prompt the drafter reads (the open view's, else the unused one). */
    draft: draftOfPrompt,
    /** The prompt the drafter wrote that waits unused, if any. */
    parked: promptDraft,
    used: promptUsed,
    setUsed: setPromptUsed,
    review: promptReview,
    /** Changes to a saved prompt wait for its text to load. */
    editsPending: pendingEdits !== null,
    /**
     * A turn is sent: an open review ends with the choices so far, and the
     * turn's answer goes to the prompt it read.
     */
    markSent: () => {
      promptReview.finish(promptDetail.content);
      sentPromptRef.current =
        promptViewOpen && promptDetail.status === 'ready'
          ? promptViewIdentity()
          : 'drafter';
    },
    showWritten: showWrittenPrompt,
    showEdits: showPromptEdits,
    /** How many of a proposal's changes fit the text, once reviewed. */
    fitting: (raw: unknown) =>
      raw && typeof raw === 'object' ? fittingRef.current.get(raw) : undefined,
    dropDraft: dropPromptDraft,
    reopenDraft: reopenPromptDraft,
    /** Forget what the drafter wrote and used (a publish ends the session). */
    forget: () => {
      setPromptDraft(null);
      setPromptUsed(false);
      usedPromptRef.current = null;
      promptDrafted.clear();
    },
    openPicker: openPickerPrompt,
    addPicker: addPickerPrompt,
    leave: promptView.leave,
    render,
    /** Leaving the picker's view with unsaved text asks first. */
    dialog: promptView.renderDialog({
      reviewing: promptReview.review !== null,
      onLeave: () => promptDrafted.clear(),
    }),
  };
}
