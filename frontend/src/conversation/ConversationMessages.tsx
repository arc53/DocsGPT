import { ACTIONS } from '@/components/ui/actions';
import {
  Fragment,
  ReactNode,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { flushSync } from 'react-dom';
import { useTranslation } from 'react-i18next';

import { Alert, AlertDescription } from '../components/ui/alert';
import { IconButton } from '../components/ui/icon-button';
import {
  MessageScroller,
  MessageScrollerButton,
  MessageScrollerContent,
  MessageScrollerItem,
  MessageScrollerProvider,
  MessageScrollerViewport,
  useMessageScroller,
} from '../components/ui/message-scroller';
import Hero from '../Hero';
import AgentStarters from '../hero/AgentStarters';
import AddToKnowledgeAction from './AddToKnowledgeAction';
import { conversationArtifactChips } from './artifactChips';
import JobCancelledRows from '../backgroundJobs/JobCancelledRow';
import WakeEventRow from '../backgroundJobs/WakeEventRow';
import type { OpenArtifactRequest } from './artifactCards';
import ChatLoadingSkeleton from './ChatLoadingSkeleton';
import ConversationBubble from './ConversationBubble';
import {
  FEEDBACK,
  Query,
  Status,
  TERMINATED_RESPONSE_PLACEHOLDER,
} from './conversationModels';
import { lastShownIndex } from './shownQueries';
import { curatedErrorText } from './curatedError';
import WorkspaceMismatchAction from './WorkspaceMismatchAction';
import StreamingStatusLine from './StreamingStatusLine';
import { pendingQuestionCall, type QuestionAction } from './questionCall';
import type { EditConfirmation } from './useConfirmSkip';
import { hasAnswerPart, isVisualCall } from './visualCall';
import { cn } from '@/lib/utils';

type ConversationMessagesProps = {
  handleQuestion: (params: {
    question: string;
    isRetry?: boolean;
    index?: number;
  }) => void;
  handleQuestionSubmission: (
    updatedQuestion?: string,
    updated?: boolean,
    index?: number,
  ) => void;
  editConfirmation?: EditConfirmation;
  /** Retrying or editing starts a new run and needs a model of its own. */
  needsModel?: boolean;
  handleFeedback?: (query: Query, feedback: FEEDBACK, index: number) => void;
  queries: Query[];
  status: Status;
  showHeroOnEmpty?: boolean;
  /**
   * The chat is still being read (opened by its URL): with nothing to show
   * yet, it draws as a loading chat, not as the empty one's hero.
   */
  isLoading?: boolean;
  /** The agent's starters, under `headerContent` while the chat is empty. */
  starters?: string[] | null;
  headerContent?: ReactNode;
  onOpenArtifact?: (artifact: OpenArtifactRequest) => void;
  onToolAction?: (
    callId: string,
    decision: 'approved' | 'denied',
    comment?: string,
  ) => void;
  /** Resumes a turn paused on clarifying questions; see ConversationBubble. */
  onQuestionAction?: (callId: string, action: QuestionAction) => void;
  isSplitView?: boolean;
  /** Active agent id; threaded into SchedulerToolCallCard. */
  agentId?: string;
  /**
   * Whether a turn whose files did not fit may offer Add to Knowledge. Only
   * the main chat, where the user picks the Knowledge the chat searches.
   */
  canAddToKnowledge?: boolean;
  /** A failed turn's files were accepted as Knowledge; ``index`` is the turn. */
  onKnowledgeAdded?: (index: number) => void;
  /**
   * Receives a function that scrolls the scroller to a prompt, and null when
   * it unmounts. The jump must run in the scroller to end its pin.
   */
  registerPromptJump?: (jump: PromptJump | null) => void;
  /**
   * How a request a workflow run stopped at shows: `chat` (the default), its
   * card, answered here; `outside`, only that the run waits (a shared chat,
   * the agent preview), where nothing would pick the rest up.
   */
  personRequestMode?: 'chat' | 'outside';
};

export type PromptJump = (index: number) => void;

// The backend's code for a turn that did not fit the model's window.
const CONTEXT_LENGTH_EXCEEDED = 'context_length_exceeded';

const MS_VIEWPORT_SELECTOR = '[data-slot="message-scroller-viewport"]';
const MS_SPACER_SELECTOR = '[data-message-scroller-spacer]';
const STICK_THRESHOLD_PX = 48;
// Within this distance of the content's end the reader has the end in view,
// so a jump's target need not be held through the next resize.
const END_RELEASE_THRESHOLD_PX = 24;
// The keys the message-scroller primitive treats as a user scroll.
const SCROLL_KEYS = new Set([
  'ArrowDown',
  'ArrowUp',
  'End',
  'Home',
  'PageDown',
  'PageUp',
  ' ',
]);

// How far below the top the primitive puts a pinned question (its default peek).
const PIN_PEEK_PX = 64;

/**
 * Whether the pointer or the focus is in the frame of a visual. Its wheel, touch
 * and key events never reach this page; only the scroll they cause does.
 */
function visualHasInput(vp: HTMLElement): boolean {
  const active = document.activeElement;
  return (
    vp.querySelector('[data-visual] iframe:hover') !== null ||
    (active?.tagName === 'IFRAME' &&
      vp.contains(active) &&
      active.closest('[data-visual]') !== null)
  );
}

/** Where the primitive scrolls to when it pins the latest question. */
function pinnedScrollTop(vp: HTMLElement): number | null {
  const question = [...vp.querySelectorAll('[data-scroll-anchor="true"]')].at(
    -1,
  );
  const content = vp.querySelector('[data-slot="message-scroller-content"]');
  if (!question || !content) return null;
  const top =
    question.getBoundingClientRect().top -
    vp.getBoundingClientRect().top +
    vp.scrollTop;
  const padding = parseFloat(getComputedStyle(content).paddingTop) || 0;
  return Math.max(0, top - padding - PIN_PEEK_PX);
}

/** The pin spacer's rendered height; 0 when the primitive shows none. */
function spacerHeight(vp: HTMLElement): number {
  return vp.querySelector<HTMLElement>(MS_SPACER_SELECTOR)?.offsetHeight ?? 0;
}

/**
 * How far the content's end lies below the viewport's bottom. The pin spacer
 * is room, not content: while it shows, the end is above the bottom and this
 * is negative.
 */
function contentEndDistance(
  vp: HTMLElement,
  spacer: number = spacerHeight(vp),
): number {
  return vp.scrollHeight - spacer - vp.scrollTop - vp.clientHeight;
}

function PromptJumpBridge({
  register,
  turnCount,
  streaming,
  stickToBottomRef,
}: {
  register?: (jump: PromptJump | null) => void;
  /** The chat's turn count: a new turn ends the previous jump's hold. */
  turnCount: number;
  /** An answer is streaming, so the chat would otherwise follow its new text. */
  streaming: boolean;
  stickToBottomRef: { current: boolean };
}) {
  const { scrollToMessage } = useMessageScroller();
  // The prompt the last jump landed on. A resize re-measures it, so a panel
  // narrowing or a window change does not leave the target above the fold.
  const jumpedRef = useRef<number | null>(null);
  // Whether the view has been away from the end since that jump. A jump that
  // starts at the end must not count its own first frames as arriving there.
  const leftEndRef = useRef(false);

  useEffect(() => {
    if (!register) return;
    register((index) => {
      const reduced =
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (streaming) {
        stickToBottomRef.current = false;
        document
          .querySelector<HTMLElement>(MS_VIEWPORT_SELECTOR)
          ?.dispatchEvent(new WheelEvent('wheel', { bubbles: true }));
      }
      jumpedRef.current = index;
      leftEndRef.current = false;
      scrollToMessage(`q-${index}`, {
        align: 'start',
        behavior: reduced || streaming ? 'auto' : 'smooth',
      });
    });
    return () => register(null);
  }, [register, scrollToMessage, streaming, stickToBottomRef]);

  // A new turn starts a new follow of its own (and the question just sent
  // pins itself); holding the old target would pull the view back on the
  // next resize, e.g. when the artifact panel shrinks after sending.
  useEffect(() => {
    jumpedRef.current = null;
  }, [turnCount]);

  useEffect(() => {
    const viewport = document.querySelector<HTMLElement>(MS_VIEWPORT_SELECTOR);
    if (!viewport || typeof ResizeObserver === 'undefined') return;
    const keepInView = () => {
      const index = jumpedRef.current;
      if (index === null) return;
      // The message may have left with its chat; nothing left to hold.
      if (!scrollToMessage(`q-${index}`, { align: 'start', behavior: 'auto' }))
        jumpedRef.current = null;
    };
    const observer = new ResizeObserver(keepInView);
    observer.observe(viewport);
    // A scroll gesture, or a drag of the native scrollbar (a pointer down on
    // it), means the reader has taken over. An explicit jump sets it again.
    const release = () => {
      jumpedRef.current = null;
    };
    // The scroll-to-end button lands on the content's end: the reader chose
    // the latest turn, so there is no earlier prompt to hold.
    const onScroll = () => {
      if (jumpedRef.current === null) return;
      if (contentEndDistance(viewport, 0) > END_RELEASE_THRESHOLD_PX)
        leftEndRef.current = true;
      else if (leftEndRef.current) jumpedRef.current = null;
    };
    viewport.addEventListener('pointerdown', release, { passive: true });
    viewport.addEventListener('wheel', release, { passive: true });
    viewport.addEventListener('touchmove', release, { passive: true });
    viewport.addEventListener('keydown', release);
    viewport.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      observer.disconnect();
      viewport.removeEventListener('pointerdown', release);
      viewport.removeEventListener('wheel', release);
      viewport.removeEventListener('touchmove', release);
      viewport.removeEventListener('keydown', release);
      viewport.removeEventListener('scroll', onScroll);
    };
  }, [scrollToMessage]);

  return null;
}

const DEFAULT_BUBBLE_MARGIN = 'mb-7';
const FIRST_QUESTION_BUBBLE_MARGIN_TOP = 'mt-5';
// Below DEFAULT_BUBBLE_MARGIN so a question groups with its own answer.
const QUESTION_BUBBLE_MARGIN_BOTTOM = 'mb-3';

export default function ConversationMessages({
  handleQuestion,
  handleQuestionSubmission,
  editConfirmation,
  needsModel = false,
  queries,
  status,
  handleFeedback,
  showHeroOnEmpty = true,
  isLoading = false,
  starters,
  headerContent,
  onOpenArtifact,
  onToolAction,
  onQuestionAction,
  isSplitView = false,
  agentId,
  canAddToKnowledge = false,
  onKnowledgeAdded,
  registerPromptJump,
  personRequestMode = 'chat',
}: ConversationMessagesProps) {
  const { t } = useTranslation();

  // Artifact refs (A1, A2, ...) are CONVERSATION-scoped on the backend — a
  // ref minted on turn 1 still resolves, and edit_artifact still accepts it,
  // on turn 5. Resolving inline links against only the current turn's
  // artifacts made "the CSV from earlier" render as dead plain text.
  // Once each: a background job's file is on the turn that started the job
  // and on the reply that reported it.
  const conversationArtifacts = useMemo(
    () => conversationArtifactChips(queries),
    [queries],
  );

  const hasMessages = queries.length > 0;
  // A stored compression summary is not shown, so the last message is the
  // last one that is.
  const lastIndex = lastShownIndex(queries);
  const lastQuery = queries[lastIndex];
  // The last turn whose run waits for a person. Editing it, or any question
  // before it, would cut the chat there and delete that turn while its request
  // stays open in Activity.
  const lastWaitingIndex = queries.findLastIndex(
    (query) => query.personRequest?.status === 'open',
  );
  const lastTurnContentLength =
    (lastQuery?.thought?.length ?? 0) + (lastQuery?.response?.length ?? 0);
  const stickToBottomRef = useRef(true);

  // pin-to-top jump
  // once the user scrolls up past the pin's reserved spacer, collapse it (via the scroller's
  // own spacerClassName) so it never lingers as dead space. Re-arms on the next
  // turn so the following question can pin to the top again.
  const [spacerCollapsed, setSpacerCollapsed] = useState(false);
  const spacerCollapsedRef = useRef(false);
  const prevQueryCountRef = useRef(queries.length);
  useEffect(() => {
    if (queries.length > prevQueryCountRef.current) {
      spacerCollapsedRef.current = false;
      setSpacerCollapsed(false);
    }
    prevQueryCountRef.current = queries.length;
  }, [queries.length]);

  // A scroll gesture (the primitive's own user-intent events) releases its pin
  // on the latest question but leaves the spacer at its height; re-armed when
  // the next question arrives. Before the follow effect, so it runs first.
  const pinReleasedRef = useRef(false);
  // The primitive goes back to following the bottom whenever the content's
  // end is in view, measured without the spacer, so with a spacer showing it
  // always is. After a gesture that meant the next resize scrolled to the end
  // with the spacer gone, and the turn dropped by the spacer's height; once
  // the answer has ended, a late diagram that outgrew the spacer scrolled the
  // question off the top. So while a spacer shows after either, the primitive
  // does not follow the bottom; it scrolls freely or keeps the question
  // pinned, and this component follows the answer's end itself.
  const [pinHeld, setPinHeld] = useState(false);
  const pinHeldRef = useRef(false);
  const holdPin = (hold: boolean, sync = false) => {
    if (pinHeldRef.current === hold) return;
    pinHeldRef.current = hold;
    if (sync) flushSync(() => setPinHeld(hold));
    else setPinHeld(hold);
  };
  useLayoutEffect(() => {
    pinReleasedRef.current = false;
    holdPin(false);
  }, [queries.length]);
  // Whether the question is pinned to the top: the follow and the resize
  // re-pin below leave the scroll to the primitive then.
  const isPinned = (vp: HTMLElement) =>
    !pinReleasedRef.current && (pinHeldRef.current || spacerHeight(vp) > 0);

  useLayoutEffect(() => {
    if (status !== 'idle' || !hasMessages) return;
    const vp = document.querySelector<HTMLElement>(MS_VIEWPORT_SELECTOR);
    if (vp && spacerHeight(vp) > 0) holdPin(true);
  }, [status, hasMessages]);

  useEffect(() => {
    if (!hasMessages) return;
    const vp = document.querySelector<HTMLElement>(MS_VIEWPORT_SELECTOR);
    if (!vp) return;
    const releasePin = () => {
      pinReleasedRef.current = true;
      // Synchronous, so the primitive reads it on the scroll this gesture makes.
      if (spacerHeight(vp) > 0) holdPin(true, true);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (SCROLL_KEYS.has(event.key)) releasePin();
    };
    // Opening or closing a step while the chat follows the answer's end
    // resized the content and the follow scrolled it straight back to the
    // bottom: the step just clicked jumped away from the pointer. A toggle is
    // a gesture too, so it stops the follow the way a wheel does (the
    // primitive only reads intent from wheel, touch and key events) and the
    // step opens in place. While the pin holds the question at the top the
    // step already stays put, so the pin is left alone; a released pin's
    // leftover spacer holds nothing, as in the follow effect.
    const onToggleClick = (event: MouseEvent) => {
      const target = event.target as Element | null;
      if (!target?.closest('[aria-expanded], [data-visual]')) return;
      if (isPinned(vp)) return;
      if (contentEndDistance(vp) >= STICK_THRESHOLD_PX) return;
      stickToBottomRef.current = false;
      vp.dispatchEvent(new WheelEvent('wheel', { bubbles: true }));
    };
    // A swipe over a visual shows up here only as a scroll. While the question
    // is pinned the primitive scrolls to one place, so a scroll that ends
    // anywhere else is the reader's: treat it as the wheel it was, or the next
    // words pull the chat back.
    const onVisualScroll = () => {
      if (!isPinned(vp) || !visualHasInput(vp)) return;
      if (vp.hasAttribute('data-autoscrolling')) return;
      const pinned = pinnedScrollTop(vp);
      if (pinned === null || Math.abs(vp.scrollTop - pinned) <= 1) return;
      vp.dispatchEvent(new WheelEvent('wheel', { bubbles: true }));
    };
    vp.addEventListener('scroll', onVisualScroll, { passive: true });
    vp.addEventListener('wheel', releasePin, { passive: true });
    vp.addEventListener('touchmove', releasePin, { passive: true });
    vp.addEventListener('keydown', onKeyDown);
    vp.addEventListener('click', onToggleClick, true);
    return () => {
      vp.removeEventListener('scroll', onVisualScroll);
      vp.removeEventListener('wheel', releasePin);
      vp.removeEventListener('touchmove', releasePin);
      vp.removeEventListener('keydown', onKeyDown);
      vp.removeEventListener('click', onToggleClick, true);
    };
  }, [hasMessages]);

  // Until the reader scrolls, a chat sits at its end and the primitive holds it
  // there. Firefox stops scroll anchoring for good after a few corrections in a
  // row, as when the visuals of a chat that opens get their heights, and the
  // text then jumped as the reader scrolled up. So with visuals the anchoring
  // waits for the first gesture.
  useEffect(() => {
    const vp = document.querySelector<HTMLElement>(MS_VIEWPORT_SELECTOR);
    if (!vp || !queries.some((query) => query.tool_calls?.some(isVisualCall)))
      return;
    const gestures = ['wheel', 'touchmove', 'keydown', 'pointerdown'];
    const anchor = () => {
      vp.style.overflowAnchor = '';
      vp.removeEventListener('scroll', onScroll);
      for (const name of gestures) vp.removeEventListener(name, anchor);
    };
    const onScroll = () => {
      if (visualHasInput(vp)) anchor();
    };
    vp.style.overflowAnchor = 'none';
    vp.addEventListener('scroll', onScroll, { passive: true });
    for (const name of gestures)
      vp.addEventListener(name, anchor, { passive: true });
    return anchor;
  }, [hasMessages]);

  // While an answer streams, its turn only grows. A row swapped for a shorter
  // one (the status line handing over to a grouped tool step, a step group
  // folding) shrank the content, and the browser clamps the scroll a frame
  // before the scroller re-pins: the turn jumped and snapped back. Each growth
  // raises the answer's min-height to match, so a shrink leaves blank space at
  // its end instead. The end of the stream (or a pause for approval) is such
  // a shrink too: the live step window folds, and with no text there is no
  // action row to take the status line's place. So the hold stays until the
  // row stops being the latest answer, when the next question arrives.
  const [streamingAnswer, setStreamingAnswer] = useState<HTMLElement | null>(
    null,
  );
  const holdStreamingAnswer = status === 'loading';
  const prevStatusRef = useRef(status);
  useLayoutEffect(() => {
    const el = streamingAnswer;
    if (!el) return;
    return () => {
      el.style.minHeight = '';
    };
  }, [streamingAnswer]);
  useLayoutEffect(() => {
    const el = streamingAnswer;
    if (!el || !holdStreamingAnswer || typeof ResizeObserver === 'undefined')
      return;
    // A retry streams a new answer into the same row, so it starts its own
    // hold; a turn resuming after an approval keeps the one it had.
    if (prevStatusRef.current !== 'awaiting_tool_actions')
      el.style.minHeight = '';
    let tallest = parseFloat(el.style.minHeight) || 0;
    const observer = new ResizeObserver(([entry]) => {
      const height =
        entry.borderBoxSize?.[0]?.blockSize ??
        el.getBoundingClientRect().height;
      if (height <= tallest) return;
      tallest = height;
      el.style.minHeight = `${height}px`;
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [streamingAnswer, holdStreamingAnswer]);
  // After the hold effect, so it reads the status the last commit had.
  useLayoutEffect(() => {
    prevStatusRef.current = status;
  }, [status]);

  useEffect(() => {
    if (!hasMessages) return;
    const vp = document.querySelector<HTMLElement>(MS_VIEWPORT_SELECTOR);
    if (!vp) return;
    const onScroll = () => {
      const dist = vp.scrollHeight - vp.scrollTop - vp.clientHeight;
      // Reading style.height (the primitive's inline value) avoids a reflow.
      const spacer = vp.querySelector<HTMLElement>(MS_SPACER_SELECTOR);
      const spacerH = spacer ? parseFloat(spacer.style.height) || 0 : 0;
      const shownSpacerH = spacerCollapsedRef.current ? 0 : spacerH;
      // At the bottom means at the content's end, spacer or not.
      stickToBottomRef.current =
        contentEndDistance(vp, shownSpacerH) < STICK_THRESHOLD_PX;
      // The spacer is gone (the scroll-to-end button, a new pin): nothing
      // left to hold.
      if (shownSpacerH === 0) holdPin(false);
      // Collapse only once the spacer has scrolled fully below the fold
      // (dist >= its height) so removing it never shifts the visible content.
      if (
        !spacerCollapsedRef.current &&
        spacerH > STICK_THRESHOLD_PX &&
        dist >= spacerH
      ) {
        spacerCollapsedRef.current = true;
        setSpacerCollapsed(true);
      }
    };
    onScroll();
    vp.addEventListener('scroll', onScroll, { passive: true });
    return () => vp.removeEventListener('scroll', onScroll);
  }, [hasMessages]);

  useLayoutEffect(() => {
    if (status !== 'loading' || !hasMessages) return;
    const vp = document.querySelector<HTMLElement>(MS_VIEWPORT_SELECTOR);
    if (!vp) return;
    // While the pin spacer holds the latest question at the top, the primitive
    // re-pins on resize a frame later; scrolling to the bottom here first made
    // the turn jump up and back on every growth. Once a gesture has released
    // the pin, its leftover spacer no longer holds anything: follow the
    // answer's end, not the spacer's, and only once it passes the bottom.
    if (isPinned(vp)) return;
    const dist = contentEndDistance(vp);
    if (stickToBottomRef.current && dist > 0) vp.scrollTop += dist;
  }, [status, lastTurnContentLength, hasMessages]);

  // The primitive re-pins to the bottom a frame after a resize, so content
  // resizing in view while the chat sat at its end (an image with no size, a
  // diagram rendering, an MCP App sizing itself, a run's artifact cards, the
  // action row at the end of a stream) painted one frame with the end pushed
  // below the fold. A ResizeObserver runs after layout and before paint, so
  // following here lands in the same frame. Growth above the viewport is the
  // browser's scroll anchoring, and a pinned question the primitive's.
  const [contentEl, setContentEl] = useState<HTMLElement | null>(null);
  useEffect(() => {
    const vp = contentEl?.closest<HTMLElement>(MS_VIEWPORT_SELECTOR);
    if (!contentEl || !vp || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      if (!stickToBottomRef.current || isPinned(vp)) return;
      const dist = contentEndDistance(vp);
      if (dist > 0) vp.scrollTop += dist;
    });
    observer.observe(contentEl);
    return () => observer.disconnect();
  }, [contentEl]);

  const columnClass = isSplitView
    ? 'w-full max-w-325 px-2'
    : 'w-full max-w-325 px-2 md:w-11/12 lg:w-10/12 xl:w-9/12 2xl:w-8/12';

  // The empty state sits directly on top of the composer with nothing between
  // them, so it takes the composer's width rather than the wider message column.
  const emptyStateColumnClass = isSplitView
    ? 'w-full max-w-290 px-2'
    : 'w-full max-w-290 px-2 md:w-10/12 lg:w-9/12 xl:w-8/12 2xl:w-7/12';

  const renderResponseView = (query: Query, index: number) => {
    const bubbleMargin = DEFAULT_BUBBLE_MARGIN;

    // Error first; reconciler-failed rows may carry partial thought/
    // tool_calls and would otherwise fall into the answer branch.
    if (query.error) {
      // A resume the server refused leaves the questions or approvals
      // waiting: answering them is the retry, and resending the prompt would
      // start a new turn.
      const waitingQuestions = pendingQuestionCall([query]) !== null;
      const waitingApprovals = Boolean(
        query.tool_calls?.some((call) => call.status === 'awaiting_approval'),
      );
      // A woken turn's prompt is the background event: retrying would send
      // it as the user's own message. A retry before a turn that waits for a
      // person would delete that turn, as an edit would.
      const retryButton =
        query.wake ||
        waitingQuestions ||
        waitingApprovals ||
        index <= lastWaitingIndex ? undefined : (
          <IconButton
            place="row"
            label={t('conversation.retry')}
            variant="ghost-muted"
            disabled={status === 'loading' || needsModel}
            onClick={() => {
              const questionToRetry = queries[index].prompt;
              handleQuestion({
                question: questionToRetry,
                isRetry: true,
                index,
              });
            }}
          >
            <ACTIONS.retry.icon aria-hidden="true" />
          </IconButton>
        );
      // Files that overflowed the window are better searched than sent:
      // offer to make them Knowledge, then the question can be asked again.
      const knowledgeFiles =
        canAddToKnowledge &&
        query.errorCode === CONTEXT_LENGTH_EXCEEDED &&
        query.attachments?.length
          ? query.attachments.flatMap(({ id, fileName }) =>
              id ? { id, fileName } : [],
            )
          : null;
      const partialResponse =
        query.response === TERMINATED_RESPONSE_PLACEHOLDER
          ? ''
          : query.response;
      const hasPartialProgress =
        query.thought ||
        query.tool_calls?.length ||
        query.research ||
        query.workflow_run_id;
      // With a part of the answer there, its bubble says what stopped it;
      // steps alone are no answer. Text a guardrail took back is already gone
      // from the query.
      const isCutShort = hasAnswerPart(query);
      // A workflow that failed keeps its steps in view: which one failed,
      // and why.
      const showPartial =
        isCutShort ||
        (query.errorCode === 'time_limit' && hasPartialProgress) ||
        Boolean(query.workflow?.steps.length) ||
        waitingQuestions ||
        waitingApprovals;
      const failure = {
        errorCode: query.errorCode,
        retryBtn: retryButton,
        errorAction: knowledgeFiles ? (
          <AddToKnowledgeAction
            files={knowledgeFiles}
            onAdded={() => onKnowledgeAdded?.(index)}
          />
        ) : query.errorCode === 'workspace_mismatch' ? (
          <WorkspaceMismatchAction agentId={agentId} />
        ) : undefined,
      };
      const errorText = curatedErrorText(
        t,
        query.error,
        query.errorCode,
        query.errorParams,
        { offersKnowledge: Boolean(knowledgeFiles), hasPart: isCutShort },
      );
      return (
        // The answer keeps its keys, or an error would start its visuals again.
        <Fragment key={`${index}-ANSWER`}>
          {showPartial ? (
            <ConversationBubble
              key="answer"
              className={bubbleMargin}
              message={partialResponse}
              type="ANSWER"
              thought={query.thought}
              sources={query.sources}
              answeredAt={query.timestamp}
              toolCalls={query.tool_calls}
              jobArtifacts={query.job_artifacts}
              segments={query.segments}
              workflowRunId={query.workflow_run_id}
              workflow={query.workflow}
              research={query.research}
              conversationArtifacts={conversationArtifacts}
              onOpenArtifact={onOpenArtifact}
              onToolAction={onToolAction}
              onQuestionAction={onQuestionAction}
              agentId={agentId}
              messageId={query.messageId}
              isStreaming={false}
              {...(isCutShort && { error: errorText, ...failure })}
            />
          ) : null}
          {!isCutShort && (
            <ConversationBubble
              className={bubbleMargin}
              message={errorText}
              type="ERROR"
              {...failure}
            />
          )}
        </Fragment>
      );
    }

    // tool_calls.length, not tool_calls — empty arrays are JS-truthy.
    // ``notice`` is included so a non-fatal notice still surfaces even when the
    // run produced no textual answer (e.g. an artifact-only workflow).
    const hasContent =
      query.thought ||
      query.response ||
      (query.tool_calls && query.tool_calls.length > 0) ||
      query.research ||
      query.notice ||
      // An artifact-only workflow run may produce no textual answer / tool_calls;
      // the run id alone is enough to render its produced artifacts.
      query.workflow_run_id ||
      // A run that stopped to ask a person may have said nothing yet.
      query.personRequest;
    if (hasContent) {
      const isCurrentlyStreaming = status === 'loading' && index === lastIndex;
      return (
        <Fragment key={`${index}-ANSWER`}>
          {query.notice ? (
            <Alert
              variant="warning"
              role="status"
              className={cn(bubbleMargin, 'mr-5 w-auto')}
            >
              <AlertDescription>{query.notice}</AlertDescription>
            </Alert>
          ) : null}
          <ConversationBubble
            key="answer"
            className={bubbleMargin}
            message={query.response}
            type={'ANSWER'}
            thought={query.thought}
            sources={query.sources}
            answeredAt={query.timestamp}
            toolCalls={query.tool_calls}
            jobArtifacts={query.job_artifacts}
            segments={query.segments}
            workflowRunId={query.workflow_run_id}
            workflow={query.workflow}
            personRequest={query.personRequest}
            personRequestMode={personRequestMode}
            research={query.research}
            conversationArtifacts={conversationArtifacts}
            onOpenArtifact={onOpenArtifact}
            onToolAction={onToolAction}
            onQuestionAction={onQuestionAction}
            feedback={query.feedback}
            isStreaming={isCurrentlyStreaming}
            drawingVisual={query.drawingVisual}
            agentId={agentId}
            messageId={query.messageId}
            handleFeedback={
              handleFeedback
                ? (feedback) => handleFeedback(query, feedback, index)
                : undefined
            }
          />
        </Fragment>
      );
    }

    if (status === 'loading' && index === lastIndex) {
      return (
        <div
          className={cn(
            'animate-in fade-in slide-in-from-bottom-1.5 group flex flex-col flex-wrap self-start duration-260 ease-out motion-reduce:animate-none',
            bubbleMargin,
          )}
        >
          <div className="flex max-w-full flex-col flex-wrap items-start self-start lg:flex-nowrap">
            <StreamingStatusLine
              label={
                query.drawingVisual
                  ? t('conversation.streamingStatus.drawingVisual')
                  : undefined
              }
              className="my-2 ml-6"
            />
          </div>
        </div>
      );
    }

    return null;
  };

  if (queries.length === 0 && isLoading) {
    return (
      <div className="flex h-full w-full justify-center overflow-hidden sm:pt-6 lg:pt-12">
        <div className={columnClass}>
          {headerContent}
          <ChatLoadingSkeleton />
        </div>
      </div>
    );
  }

  if (queries.length === 0) {
    return (
      <div className="flex h-full w-full justify-center overflow-y-auto will-change-scroll sm:pt-6 lg:pt-12">
        <div className={emptyStateColumnClass}>
          {showHeroOnEmpty ? (
            <>
              {headerContent}
              <Hero handleQuestion={handleQuestion} />
            </>
          ) : (
            // The agent's card on top, its starters down by the composer,
            // where the hero's suggestions sit.
            <div className="flex h-full flex-col">
              {headerContent}
              <AgentStarters
                className="mt-auto mb-3"
                starters={starters}
                onAsk={(question) => handleQuestion({ question })}
              />
            </div>
          )}
        </div>
      </div>
    );
  }

  return (
    <MessageScrollerProvider autoScroll={!pinHeld}>
      <PromptJumpBridge
        register={registerPromptJump}
        turnCount={queries.length}
        streaming={status === 'loading'}
        stickToBottomRef={stickToBottomRef}
      />
      <MessageScroller>
        <MessageScrollerViewport className="sm:pt-6 lg:pt-12">
          <MessageScrollerContent
            ref={setContentEl}
            spacerClassName={spacerCollapsed ? 'max-h-0' : undefined}
            className={cn('mx-auto pb-7', columnClass)}
          >
            {headerContent}
            {queries.map((query, index) => {
              if (query.compressionSummary) return null;
              const responseView = renderResponseView(query, index);
              return (
                <Fragment key={`${index}-query-fragment`}>
                  <MessageScrollerItem messageId={`q-${index}`} scrollAnchor>
                    {query.wake ? (
                      <WakeEventRow
                        wake={query.wake}
                        prompt={query.prompt}
                        className={cn(
                          QUESTION_BUBBLE_MARGIN_BOTTOM,
                          index === 0 ? FIRST_QUESTION_BUBBLE_MARGIN_TOP : '',
                        )}
                      />
                    ) : (
                      <ConversationBubble
                        className={cn(
                          QUESTION_BUBBLE_MARGIN_BOTTOM,
                          index === 0 ? FIRST_QUESTION_BUBBLE_MARGIN_TOP : '',
                        )}
                        message={query.prompt}
                        sliderValues={query.sliderValues}
                        type="QUESTION"
                        handleUpdatedQuestionSubmission={
                          handleQuestionSubmission
                        }
                        editConfirmation={editConfirmation}
                        needsModel={needsModel}
                        // A turn whose run waits for a person is not edited,
                        // nor any question before it: a new run would start
                        // while the request stays open in Activity, and its
                        // card would go.
                        canEdit={index > lastWaitingIndex}
                        questionNumber={index}
                        sources={query.sources}
                        filesAttached={query.attachments}
                      />
                    )}
                  </MessageScrollerItem>
                  {responseView && (
                    <MessageScrollerItem
                      messageId={`a-${index}`}
                      ref={index === lastIndex ? setStreamingAnswer : undefined}
                    >
                      {responseView}
                    </MessageScrollerItem>
                  )}
                  {query.tool_calls?.some((call) => call.job_id) && (
                    <MessageScrollerItem messageId={`c-${index}`}>
                      <JobCancelledRows toolCalls={query.tool_calls} />
                    </MessageScrollerItem>
                  )}
                </Fragment>
              );
            })}
          </MessageScrollerContent>
        </MessageScrollerViewport>
        <MessageScrollerButton />
      </MessageScroller>
    </MessageScrollerProvider>
  );
}
