import { type ReactNode, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useLocation, useNavigate } from 'react-router-dom';

import { Button } from '@/components/ui/button';
import { MetaLine } from '@/components/ui/meta-line';

import type { Prompt } from '../models/misc';
import {
  fetchPromptList,
  latestPromptList,
} from '../preferences/preferenceApi';
import { selectToken, setPrompts } from '../preferences/preferenceSlice';
import UsedByAgents from '../settings/UsedByAgents';
import { selectCanCreateHere } from '../settings/workspaceAccess';
import { can } from '../utils/accessUtils';
import { agentUseCount } from '../utils/resourceUsage';
import { captureWorkspace } from '../workspace/requestWorkspace';
import type { PromptEditorProps } from './PromptEditor';
import { PromptView } from './PromptView';
import {
  PromptConflictNotice,
  PromptLeaveDialog,
  PromptSaveButton,
  promptSaveDisabled,
} from './PromptViewChrome';
import { usePromptDetail } from './usePromptDetail';

/** A save in the view went through. */
export type PromptViewSaved = {
  id: string;
  name: string;
  /**
   * A new prompt (Add, a copy), or a copy kept after a conflict of the
   * prompt the host has picked: the host picks it.
   */
  created: boolean;
  /** The prompt as the list had it before the save; none for a new one. */
  listed?: Prompt;
};

export type PromptViewOptions = {
  /** The listed prompts (the picker's list). */
  prompts: Prompt[];
  /**
   * The picker's trigger: closing the view scrolls it into view and hands
   * focus back to it when the button that closed the view took focus along.
   */
  returnFocusId?: string;
  /**
   * The view stands in place of a page: each opening pushes a history
   * entry, so browser Back returns to the page. Off for a view in a panel.
   */
  history?: boolean;
  /** The folder a new prompt (Add, a copy) is filed in; none by default. */
  folderId?: string | null;
  /**
   * The prompt the host has picked now: a copy kept after a conflict over
   * it stands in for it (`created`).
   */
  getPickedId?: () => string | null | undefined;
  /**
   * A save went through. The pickers' list already has it; the view closes
   * right after. None for a save that lands after its prompt was left.
   */
  onSaved?: (saved: PromptViewSaved) => void;
  /** Every close, first (a host's own state about the open prompt). */
  onClose?: () => void;
  /**
   * The view is being left (the crumb, browser Back): return true to close
   * at once, without asking about unsaved text (the host keeps it).
   */
  onLeave?: () => boolean;
};

/** How the view draws; the host places the node (in place, in a panel). */
export type PromptViewRenderOptions = {
  /** The crumb back to the host: its name (the agent's, the step's). */
  parentLabel: string;
  /** The crumb's last part; by default the prompt's name or Add prompt. */
  label?: string;
  /**
   * The muted line under the crumb row; by default a built-in's or a
   * copy's note, and with `showUsedBy` the agents that use the prompt.
   * null draws none.
   */
  byline?: ReactNode | null;
  /** The default byline names the agents that use the prompt. */
  showUsedBy?: boolean;
  /** Buttons before Save in the crumb row (the drafter's wand). */
  actions?: ReactNode;
  /**
   * An Alert above the fields, before a refused save's notice (who else a
   * change reaches).
   */
  warning?: ReactNode;
  /** Save's label; Save by default. */
  saveLabel?: string;
  /** Save waits (a drafter turn runs, a review is open). */
  busy?: boolean;
  /**
   * The text is locked (a drafter turn runs); it is also locked while a
   * save runs.
   */
  locked?: boolean;
  /** The editor's drafter parts: a review and the Drafted marks. */
  editor?: Pick<
    PromptEditorProps,
    'review' | 'onDecide' | 'draftedName' | 'draftedContent'
  >;
  /** The fields' id prefix. */
  idPrefix?: string;
};

/**
 * A prompt opened from a picker: a saved one to edit (or to read when the
 * role can't change it) or a new one, shown by `render` wherever the host
 * places it, in place of its form or in a panel. Save keeps the pickers'
 * list current and closes the view; leaving it with unsaved text asks
 * first (`renderDialog`). With `history`, browser Back closes it.
 *
 * Args:
 *   options: The listed prompts, where focus goes back on close, whether
 *     the view keeps a history entry, a new prompt's folder, and the host's
 *     save, close and leave callbacks.
 *
 * Returns:
 *   `detail` (the open prompt's state, see `usePromptDetail`), whether it
 *   is `open` and `dirty`, `openPrompt` and `addPrompt`, `close`, `leave`
 *   (false while it asks about unsaved text), `render` for the view and
 *   `renderDialog` for its leave question.
 */
export function usePromptView({
  prompts,
  returnFocusId,
  history = false,
  folderId = null,
  getPickedId,
  onSaved,
  onClose,
  onLeave,
}: PromptViewOptions) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  // A copy is saved in the current workspace, so it needs create there.
  const canCreateHere = useSelector(selectCanCreateHere);
  const location = useLocation();

  /**
   * Load the prompts the pickers read again (after a prompt is saved). An
   * answer from before a workspace switch is dropped: it lists the old
   * workspace's prompts. One overtaken by a later load gets that load's
   * list (`fetchPromptList`, `latestPromptList`).
   */
  const reloadPrompts = () => {
    const workspace = captureWorkspace();
    return fetchPromptList(token)
      .then((fetched) => {
        const list = latestPromptList(fetched);
        if (Array.isArray(list) && workspace.isCurrent())
          dispatch(setPrompts(list));
      })
      .catch((error: unknown) => console.error(error));
  };

  // Leaving with unsaved text asks first.
  const [leaving, setLeaving] = useState(false);
  // Where the host goes once the view is left (its panel closes, another
  // step opens): run as the view closes, dropped when the user stays.
  const afterLeave = useRef<(() => void) | null>(null);
  useEffect(() => {
    if (!leaving) afterLeave.current = null;
  }, [leaving]);
  const detail = usePromptDetail({
    prompts,
    folderId,
    onSaved: (saved) => handleSaved(saved),
  });
  const open = detail.target !== null;

  const viewInHistory =
    history &&
    (location.state as { promptView?: boolean } | null)?.promptView === true;
  // Back onto the view's entry with no view open (the page was left through
  // the sidebar while it was): the entry goes too, so one more Back leaves
  // the page rather than two.
  useEffect(() => {
    if (viewInHistory && !open) navigate(-1);
    // Only as the host mounts.
  }, []);
  /** Push the entry Back pops, keeping what the current one holds. */
  const pushEntry = () => {
    const state =
      location.state && typeof location.state === 'object'
        ? location.state
        : {};
    navigate(
      {
        pathname: location.pathname,
        search: location.search,
        hash: location.hash,
      },
      { state: { ...state, promptView: true } },
    );
  };
  // Each opening pushes the history entry Back pops, unless one is there.
  useEffect(() => {
    if (!history || !open || viewInHistory) return;
    pushEntry();
  }, [detail.key]);

  const viewRef = useRef<HTMLDivElement>(null);
  // Each opening takes focus when the control that opened it took focus
  // along (the picker's Edit unmounts as the view replaces it): to the name
  // when it can be typed in (Add, a copy), else to the crumb back.
  useEffect(() => {
    if (!open) return;
    const frame = requestAnimationFrame(() => {
      const view = viewRef.current;
      const active = document.activeElement;
      if (!view || (active && active !== document.body && active.isConnected))
        return;
      const first =
        view.querySelector<HTMLElement>(
          'input:not(:disabled):not([readonly])',
        ) ?? view.querySelector<HTMLElement>('button');
      first?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [detail.key]);

  /**
   * Close the view and drop its history entry, and its leave question with
   * it (a toolbar save landing while it asks).
   */
  const close = () => {
    onClose?.();
    detail.close();
    setLeaving(false);
    if (viewInHistory) navigate(-1);
    const next = afterLeave.current;
    afterLeave.current = null;
    next?.();
    if (!returnFocusId) return;
    // Back where the prompt is picked, with focus there when the view's
    // button that closed it took it along.
    requestAnimationFrame(() => {
      const picker = document.getElementById(returnFocusId);
      picker?.scrollIntoView?.({ block: 'center' });
      const active = document.activeElement;
      if (!active || active === document.body || !active.isConnected)
        picker?.focus({ preventScroll: true });
    });
  };

  /**
   * Back to the host (the crumb, or browser Back with `popped`): unsaved
   * text asks first, unless the host's `onLeave` keeps it. Returns whether
   * the view closed (false while it asks).
   *
   * Args:
   *   popped: Browser Back left the view's history entry.
   *   then: Where the host goes once the view is left (its panel closes,
   *     another step opens): at once, or after the question's Save or
   *     Don't save; never when the user stays.
   */
  const leave = (popped = false, then?: () => void): boolean => {
    afterLeave.current = then ?? null;
    if (onLeave?.()) {
      close();
      return true;
    }
    if (detail.dirty) {
      // Browser Back already left the entry: put it back while asking, with
      // the rest of what the entry held.
      if (popped) pushEntry();
      setLeaving(true);
      return false;
    }
    close();
    return true;
  };

  const wasInHistoryRef = useRef(viewInHistory);
  useEffect(() => {
    const was = wasInHistoryRef.current;
    wasInHistoryRef.current = viewInHistory;
    if (was && !viewInHistory && open) leave(true);
  }, [viewInHistory]);

  /** Open a listed prompt: to edit, or to read when the role can't. */
  const openPrompt = (prompt: Prompt) => detail.open(prompt);
  /**
   * Open a new prompt (the picker's Add prompt), empty or holding `fields`
   * (a workflow step's text, saved as a prompt).
   */
  const addPrompt = (fields?: { name: string; content: string }) =>
    fields ? detail.openWith(fields) : detail.add();

  /**
   * A save went through: the pickers' list has it at once (and is read
   * again), the host hears of it, and the view closes. A save that lands
   * after its prompt was left (another may be open now) only updates the
   * list. After a workspace switch the list on hand is the old workspace's:
   * it isn't written, only read again for the workspace now open.
   */
  const handleSaved = ({
    id,
    name,
    current,
    sameWorkspace,
  }: {
    id: string;
    name: string;
    current: boolean;
    sameWorkspace: boolean;
  }) => {
    const target = detail.target;
    const listed = prompts.find((prompt) => prompt.id === id);
    if (sameWorkspace)
      dispatch(
        setPrompts(
          listed
            ? prompts.map((prompt) =>
                prompt.id === id ? { ...prompt, name } : prompt,
              )
            : [...prompts, { id, name, type: 'private' }],
        ),
      );
    void reloadPrompts();
    if (!current) return;
    const created =
      target?.kind === 'new' ||
      (target?.kind === 'edit' &&
        target.prompt.id !== id &&
        getPickedId?.() === target.prompt.id);
    onSaved?.({ id, name, created, listed });
    close();
  };

  /** The view; null while none is open. */
  const render = ({
    parentLabel,
    label,
    byline,
    showUsedBy = false,
    actions,
    warning,
    saveLabel,
    busy = false,
    locked = false,
    editor,
    idPrefix = 'prompt-view',
  }: PromptViewRenderOptions) => {
    const view = detail.target;
    if (!view) return null;
    // The open prompt as the list has it (a built-in says so in the byline).
    const saved = view.kind === 'edit' ? view.prompt : null;
    const builtIn = saved?.type === 'public';
    // A prompt to read offers its copy (the Prompts page's Duplicate), which
    // opens here to edit and save as the caller's own.
    const canDuplicate =
      detail.readOnly && !!saved && canCreateHere && can(saved, 'duplicate');
    // A built-in says so in the byline, which points at Duplicate; one that
    // can't be copied here, and a shared one the role can't change, get the
    // view-only notice.
    const builtInNote = builtIn && canDuplicate;
    const defaultByline = [
      builtInNote ? t('modals.prompts.viewDescription') : null,
      view.kind === 'new' && view.copyOf
        ? t('modals.prompts.duplicateDescription', {
            name: view.copyOf,
            interpolation: { escapeValue: false },
          })
        : null,
      showUsedBy && saved && agentUseCount(saved.used_by) > 0 ? (
        <UsedByAgents key="used-by" usage={saved.used_by} />
      ) : null,
    ].filter(Boolean);
    const shownByline =
      byline !== undefined ? (
        byline
      ) : defaultByline.length > 0 ? (
        <MetaLine>
          {defaultByline.length === 1 ? defaultByline[0] : defaultByline}
        </MetaLine>
      ) : null;
    const disabled = promptSaveDisabled(detail, busy);
    return (
      <PromptView
        ref={viewRef}
        parent={{ label: parentLabel, onClick: () => leave() }}
        label={
          label ??
          (saved
            ? saved.name
            : view.kind === 'new' && view.copyOf
              ? t('modals.prompts.duplicatePrompt')
              : t('modals.prompts.addPrompt'))
        }
        actions={
          <>
            {actions}
            {canDuplicate && saved && (
              <Button
                place="chrome"
                type="button"
                onClick={() => void detail.duplicate(saved)}
              >
                {t('settings.prompts.duplicate')}
              </Button>
            )}
            {!detail.readOnly && (
              <PromptSaveButton
                detail={detail}
                disabled={disabled}
                label={saveLabel}
              />
            )}
          </>
        }
        byline={shownByline}
        loading={detail.status === 'loading'}
        onRetry={detail.status === 'error' ? detail.retry : undefined}
        notice={
          <>
            {warning}
            <PromptConflictNotice detail={detail} disabled={disabled} />
          </>
        }
        idPrefix={idPrefix}
        name={detail.name}
        setName={detail.setName}
        content={detail.content}
        setContent={detail.setContent}
        isReadOnly={detail.readOnly}
        showViewOnlyNotice={detail.readOnly && !builtInNote}
        {...editor}
        nameError={
          detail.nameExists && detail.name
            ? t('modals.prompts.nameExists')
            : undefined
        }
        // A save sends the text as it stood: a later change would be lost.
        locked={locked || detail.saving}
      />
    );
  };

  /**
   * The question on leaving with unsaved text; null while none is asked.
   *
   * Args:
   *   options: `reviewing` while the drafter's changes are under review in
   *     the text, and `onLeave`, called as the user leaves without saving.
   */
  const renderDialog = (
    options: { reviewing?: boolean; onLeave?: () => void } = {},
  ) =>
    leaving ? (
      <PromptLeaveDialog
        detail={detail}
        reviewing={options.reviewing ?? false}
        onClose={() => setLeaving(false)}
        onLeave={() => {
          options.onLeave?.();
          close();
        }}
      />
    ) : null;

  return {
    detail,
    open,
    /** The open view has unsaved text. */
    dirty: open && detail.dirty,
    openPrompt,
    addPrompt,
    close,
    leave,
    render,
    renderDialog,
  };
}

export type PromptViewState = ReturnType<typeof usePromptView>;
