import { SplitButton } from '@/components/ui/split-button';
import { StepIcon } from '@/conversation/StepGroup';
import { StatusTag } from '@/components/ui/status-mark';
import { ACTIONS } from '@/components/ui/actions';
import { envVar } from '@/env';
import { cn, focusRing } from '@/lib/utils';
import 'katex/dist/katex.min.css';

import {
  ChevronDown,
  ChevronRight,
  Database,
  FileText,
  Paperclip,
  ThumbsDown,
  ThumbsUp,
} from 'lucide-react';
import {
  forwardRef,
  Fragment,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import { ArtifactCardList } from '../components/ArtifactCard';
import CopyButton from '../components/CopyButton';

import { Alert, AlertDescription, AlertTitle } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { CodeBlock } from '../components/ui/code-block';
import { EmptyState } from '../components/ui/empty-state';
import { IconButton } from '../components/ui/icon-button';
import { Input } from '../components/ui/input';
import { SidePanel } from '../components/ui/side-panel';
import { Textarea } from '../components/ui/textarea';
import SpeakButton from '../components/TextToSpeechButton';
import ToolIcon from '../components/ToolIcon';
import { useOutsideAlerter } from '../hooks';
import {
  selectSelectedDocs,
  selectTtsAvailable,
} from '../preferences/preferenceSlice';
import {
  isToolCallRunning,
  toolCallTitle,
} from '../utils/streamingStatusUtils';
import AnswerFlow from './AnswerFlow';
import AnswerBy from './AnswerBy';
import ConnectToolCallBar from './ConnectToolCallBar';
import ConnectorIcon from '../connectors/ConnectorIcon';
import { connectorIconKey } from '../connectors/i18n';
import { AnswerSegment } from './answerSegments';
import {
  cardsFromToolCalls,
  openRequest,
  orderArtifactCards,
  type OpenArtifactRequest,
} from './artifactCards';
import { deriveArtifactChips, type JobArtifact } from './artifactChips';
import {
  type AnswerSource,
  sourceHref,
  useChatCompanion,
} from './chatCompanion';
import {
  FEEDBACK,
  MESSAGE_TYPE,
  ResearchState,
  type SliderValue,
  WorkflowProgress,
} from './conversationModels';
import type { ChatRequestView } from '../personRequests/chatRequest';
import { useChatRequest } from '../personRequests/useChatRequest';
import PersonRequestCard, {
  requestStepDetail,
  shownStatus,
} from './PersonRequestCard';
import ResearchProgress from './ResearchProgress';
import WorkflowRunProgress from './WorkflowRunProgress';
import SourcesPanel from './SourcesPanel';
import ToolCallCard from './ToolCallCard';
import QuestionBlock from './QuestionBlock';
import type { QuestionAction } from './questionCall';
import SliderValues from './SliderValues';
import type { EditConfirmation } from './useConfirmSkip';
import { shownArguments, ToolCallsType } from './types';
import { approveAllToolCalls, decideToolCall } from './conversationSlice';
import { formatCount } from '../utils/dateTimeUtils';
import {
  HeldDecisionBadge,
  UndoDecisionButton,
  useTurnApprovals,
  WaitingForOthersNote,
} from './heldDecision';
import type { AppDispatch } from '../store';
import { useRunArtifacts } from './useRunArtifacts';
import { hasVisual } from './visualCall';
import { answerMarkdown, useReadVisual } from './visualPage';
import { wikiWriteActionKey, wikiWritePath } from './wikiToolCall';

const DisableSourceFE = envVar('VITE_DISABLE_SOURCE_FE') === 'true';

const ConversationBubble = forwardRef<
  HTMLDivElement,
  {
    message?: string;
    type: MESSAGE_TYPE;
    className?: string;
    feedback?: FEEDBACK;
    handleFeedback?: (feedback: FEEDBACK) => void;
    thought?: string;
    sources?: AnswerSource[];
    /** When the answer was saved, so its sources can tell a later re-index. */
    answeredAt?: string;
    toolCalls?: ToolCallsType[];
    /** Arrival order of the answer's parts; drives inline rendering. */
    segments?: AnswerSegment[];
    /** Set when this answer came from a workflow agent run; renders the
     * run's produced artifacts as click-through chips/previews. */
    workflowRunId?: string;
    /** A workflow agent's steps; shown above the answer while they run. */
    workflow?: WorkflowProgress;
    /** The request the workflow run stopped at (an Ask a Person step). */
    personRequest?: ChatRequestView;
    /**
     * `chat` (the default): the request's card, kept current and answered
     * here. `outside`: only that the run waits (a share, a preview).
     */
    personRequestMode?: 'chat' | 'outside';
    research?: ResearchState;
    retryBtn?: React.ReactElement;
    /** What stopped an ANSWER half way, shown below the part that is there. */
    error?: string;
    /**
     * Why the turn failed, when the backend says. Its presence marks the
     * error as curated text for the user rather than a raw exception.
     */
    errorCode?: string;
    /**
     * A fix for a failed turn's error (Add to Knowledge): inline content, put
     * at the end of the message's paragraph.
     */
    errorAction?: React.ReactNode;
    questionNumber?: number;
    isStreaming?: boolean;
    /** The model is writing a visual right now. */
    drawingVisual?: boolean;
    handleUpdatedQuestionSubmission?: (
      updatedquestion?: string,
      updated?: boolean,
      index?: number,
    ) => void;
    editConfirmation?: EditConfirmation;
    filesAttached?: { id?: string; fileName: string }[];
    /** The sliders of visuals that went with a question. */
    sliderValues?: SliderValue[];
    /** A question may be edited (default); see ConversationMessages. */
    canEdit?: boolean;
    /** A missing selection pauses editing without discarding an open draft. */
    needsModel?: boolean;
    /**
     * The conversation's files through this answer. Refs are conversation-
     * scoped, so a link may point at an earlier turn's file.
     */
    conversationArtifacts?: ReturnType<typeof deriveArtifactChips>;
    /** Files of the background jobs this answer reports; shown in its rail. */
    jobArtifacts?: JobArtifact[];
    onOpenArtifact?: (artifact: OpenArtifactRequest) => void;
    onToolAction?: (
      callId: string,
      decision: 'approved' | 'denied',
      comment?: string,
    ) => void;
    /**
     * Resumes a turn paused on clarifying questions (`ask_user`) with the
     * answers or Just answer; without it the questions can't be answered.
     */
    onQuestionAction?: (callId: string, action: QuestionAction) => void;
    /** Active agent id; refreshes the Schedules tab from SchedulerToolCallCard. */
    agentId?: string;
    /** The saved message behind this answer, for an MCP App view to read its result back. */
    messageId?: string;
  }
>(function ConversationBubble(
  {
    message,
    type,
    className,
    feedback,
    handleFeedback,
    thought,
    sources,
    answeredAt,
    toolCalls,
    segments,
    workflowRunId,
    workflow,
    personRequest,
    personRequestMode = 'chat',
    research,
    retryBtn,
    error,
    errorCode,
    errorAction,
    questionNumber,
    isStreaming,
    drawingVisual,
    handleUpdatedQuestionSubmission,
    editConfirmation,
    filesAttached,
    sliderValues,
    canEdit = true,
    needsModel = false,
    conversationArtifacts,
    jobArtifacts,
    onOpenArtifact,
    onToolAction,
    onQuestionAction,
    agentId,
    messageId,
  },
  ref,
) {
  const { t, i18n } = useTranslation();
  // The request the run stopped at, kept current; its card and its step
  // in the run's list read the same state.
  const chatRequest = useChatRequest(
    personRequest,
    personRequestMode === 'chat',
  );
  // const bubbleRef = useRef<HTMLDivElement | null>(null);
  const selectedDocs = useSelector(selectSelectedDocs);
  const ttsAvailable = useSelector(selectTtsAvailable);
  const [isEditClicked, setIsEditClicked] = useState(false);
  // A question that gets locked (an answer started) closes its open editor.
  if (isEditClicked && !canEdit) setIsEditClicked(false);
  const [editInputBox, setEditInputBox] = useState<string>('');
  const messageRef = useRef<HTMLDivElement>(null);
  const [shouldShowToggle, setShouldShowToggle] = useState(false);

  const companion = useChatCompanion();
  const [isSidebarOpen, setIsSidebarOpen] = useState<boolean>(false);
  // The modal panel's open source; the docked slot keeps its own.
  const [openSourceIndex, setOpenSourceIndex] = useState<number | null>(null);
  // The chat's docked slot when there is one, else a modal panel. An index
  // opens that source's reader; none opens the list.
  const openSources = useCallback(
    (index?: number) => {
      if (companion?.openSources && sources)
        companion.openSources(sources, index, answeredAt);
      else {
        setOpenSourceIndex(index ?? null);
        setIsSidebarOpen(true);
      }
    },
    [companion, sources, answeredAt],
  );
  const editableQueryRef = useRef<HTMLDivElement>(null);
  const [isQuestionCollapsed, setIsQuestionCollapsed] = useState(true);

  const readVisual = useReadVisual();
  const showsVisual = hasVisual(toolCalls);
  // Only a view that can open an artifact lists the run's (a shared chat
  // can't, and its reader may not own the run).
  const runArtifacts = useRunArtifacts(
    onOpenArtifact ? workflowRunId : undefined,
    isStreaming,
  );
  // This turn's artifacts, from its tool calls and its workflow run, as cards.
  const artifactCards = useMemo(
    () =>
      orderArtifactCards([
        ...cardsFromToolCalls(toolCalls, jobArtifacts),
        ...runArtifacts.items,
      ]),
    [toolCalls, jobArtifacts, runArtifacts.items],
  );
  // Links use write order, before cards are grouped by kind. As for cards,
  // a tool's own version wins if the workflow list also reports its id.
  const turnArtifacts = useMemo(() => {
    const files = deriveArtifactChips(toolCalls, jobArtifacts, 'last');
    if (!runArtifacts.items.length) return files;
    const ids = new Set(files.map((file) => file.id));
    // The run's cards stay in creation order. Only the link targets follow
    // later edits, keeping the original order for ties and undated files.
    const runFiles = runArtifacts.items
      .filter((item) => !ids.has(item.id))
      .sort((a, b) => (a.writtenAt ?? 0) - (b.writtenAt ?? 0));
    return [...files, ...runFiles];
  }, [toolCalls, jobArtifacts, runArtifacts.items]);
  // Names this answer's artifact list in the side panel.
  const artifactListKey = useId();
  const syncArtifactList = companion?.syncArtifactList;
  useEffect(() => {
    syncArtifactList?.(artifactListKey, artifactCards);
  }, [syncArtifactList, artifactListKey, artifactCards]);

  useOutsideAlerter(
    editableQueryRef,
    () => {
      // A click in the model picker or the skip dialog leaves the edit intact.
      if (!needsModel && !editConfirmation?.open) setIsEditClicked(false);
    },
    [],
    true,
  );

  useEffect(() => {
    if (messageRef.current) {
      const height = messageRef.current.scrollHeight;
      setShouldShowToggle(height > 84);
    }
  }, [message]);

  const canSubmitEdit =
    canEdit &&
    !needsModel &&
    !!editInputBox.trim() &&
    editInputBox.trim() !== (message ?? '').trim();
  const handleEditClick = () => {
    if (!canSubmitEdit) return;
    const submit = () => {
      setIsEditClicked(false);
      handleUpdatedQuestionSubmission?.(editInputBox, true, questionNumber);
    };
    if (editConfirmation) editConfirmation.confirm(submit);
    else submit();
  };
  // A workflow run that answered only with files: nothing to show until it
  // has one (or its list failed), once it has finished.
  if (
    type === 'ANSWER' &&
    workflowRunId &&
    !isStreaming &&
    !message &&
    !thought &&
    !research &&
    !workflow?.steps.length &&
    !toolCalls?.length &&
    !segments?.length &&
    !sources?.length &&
    !personRequest &&
    artifactCards.length === 0 &&
    !runArtifacts.failed
  )
    return null;
  let bubble;
  if (type === 'QUESTION') {
    bubble = (
      <div className={cn('group', className)}>
        <div className="flex flex-col items-end">
          {filesAttached && filesAttached.length > 0 && (
            <div className="mr-5 mb-4 flex flex-wrap justify-end gap-2">
              {filesAttached.map((file, index) => (
                <div
                  key={index}
                  title={file.fileName}
                  className="bg-answer-surface text-foreground flex items-center rounded-xl p-2 text-sm"
                >
                  <div className="bg-primary mr-2 items-center justify-center rounded-lg p-1.5">
                    <Paperclip
                      aria-label={t('conversation.attachments.attachment')}
                      className="text-primary-foreground size-3.75"
                    />
                  </div>
                  <span
                    className="max-w-37.5 truncate font-normal"
                    title={file.fileName}
                  >
                    {file.fileName}
                  </span>
                </div>
              ))}
            </div>
          )}
          {!!sliderValues?.length && (
            <SliderValues values={sliderValues} className="mr-5 mb-4 ml-2" />
          )}
          <div ref={ref} className="flex flex-row-reverse justify-items-start">
            {!isEditClicked && (
              <>
                {/* ``mr-3`` plus the pill's own ``mr-2`` puts the question's
                    right edge on the answer's ``mr-5`` gutter. */}
                <div className="relative mr-3 flex w-full min-w-0 flex-col">
                  <div className="bg-secondary text-foreground mr-2 ml-2 flex max-w-full min-w-0 items-start gap-2 rounded-3xl px-5 py-4 text-sm leading-normal wrap-anywhere whitespace-pre-wrap sm:text-base">
                    <div
                      ref={messageRef}
                      className={cn(
                        isQuestionCollapsed ? 'line-clamp-4' : '',
                        'w-full min-w-0',
                      )}
                    >
                      {message}
                    </div>
                    {shouldShowToggle && (
                      <IconButton
                        place="row"
                        label={
                          isQuestionCollapsed
                            ? t('conversation.question.expand')
                            : t('conversation.question.collapse')
                        }
                        variant="ghost-muted"
                        onClick={(e) => {
                          e.stopPropagation();
                          setIsQuestionCollapsed(!isQuestionCollapsed);
                        }}
                        className="ml-1"
                      >
                        <ChevronDown
                          aria-hidden
                          className={cn(
                            'size-4 transition-transform duration-200',
                            !isQuestionCollapsed && 'rotate-180',
                          )}
                        />
                      </IconButton>
                    )}
                  </div>
                  <div className="mt-1 mr-2 flex justify-end gap-1 opacity-0 transition-opacity group-focus-within:opacity-100 group-hover:opacity-100 pointer-coarse:opacity-100">
                    <CopyButton textToCopy={message ?? ''} />
                    {canEdit && (
                      <IconButton
                        place="row"
                        label={t('conversation.edit.label')}
                        icon={ACTIONS.edit.icon}
                        variant="ghost-muted"
                        disabled={needsModel}
                        onClick={() => {
                          setIsEditClicked(true);
                          setEditInputBox(message ?? '');
                        }}
                      />
                    )}
                  </div>
                </div>
              </>
            )}
          </div>
          {isEditClicked && (
            <div
              ref={editableQueryRef}
              className="mx-auto flex w-full flex-col gap-4 rounded-lg bg-transparent p-4"
            >
              <Textarea
                placeholder={t('conversation.edit.placeholder')}
                aria-label={t('conversation.edit.placeholder')}
                onChange={(e) => {
                  setEditInputBox(e.target.value);
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    handleEditClick();
                  }
                }}
                rows={5}
                value={editInputBox}
                size="lg"
                resize="none"
              />
              <div className="flex items-center justify-end gap-2">
                <Button
                  place="row"
                  type="button"
                  variant="ghost"
                  onClick={() => setIsEditClicked(false)}
                >
                  {t('conversation.edit.cancel')}
                </Button>
                <Button
                  place="row"
                  type="button"
                  onClick={handleEditClick}
                  disabled={!canSubmitEdit}
                >
                  {t('conversation.edit.update')}
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>
    );
  } else {
    const showSources = !(
      DisableSourceFE ||
      type === 'ERROR' ||
      sources?.length === 0
    );
    const failure = type === 'ERROR' ? message : error;
    bubble = (
      <div
        ref={ref}
        className={cn(
          'flex max-w-full min-w-0 flex-wrap self-start',
          className,
          'group flex-col',
        )}
      >
        {!showSources
          ? null
          : sources && (
              // Stretched, not shrink-to-fit: the grid below sizes off this box,
              // so a fit-content parent would leave its width to the cards.
              <div className="mb-4 flex w-full flex-col flex-wrap items-start self-stretch lg:flex-nowrap">
                {/* A step row like Reasoning and the tool steps below it: same
                    metrics, icon on the ml-6 column, and it opens the full list. */}
                <Button
                  place="row"
                  type="button"
                  variant="ghost"
                  aria-haspopup={companion?.openSources ? undefined : 'dialog'}
                  onClick={() => openSources()}
                  className="my-2 ml-3.5 w-fit"
                >
                  <Database className="text-muted-foreground" aria-hidden />
                  <span className="text-muted-foreground">
                    {t('conversation.sources.title')}
                  </span>
                  <span className="text-muted-foreground/70 font-normal">
                    {sources.length}
                  </span>
                  <ChevronRight className="text-muted-foreground" aria-hidden />
                </Button>
                {/* Width comes from the stretched parent minus these margins;
                    w-full here would be the column width plus them. */}
                <div className="animate-in fade-in mr-5 ml-6 duration-160 ease-out motion-reduce:animate-none">
                  <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
                    {sources?.slice(0, 3)?.map((source, index) => {
                      const href = sourceHref(source);
                      return (
                        <div
                          key={index}
                          id={`source-${index}`}
                          className="relative"
                        >
                          {/* Stretched button: its ::after covers the card, so the
                            whole card opens the sheet; the URL link is a sibling
                            above it (z-10), never nested inside a button. */}
                          <div className="bg-answer-surface hover:bg-accent has-[>button:focus-visible]:ring-ring/50 relative h-28 rounded-4xl p-4 has-[>button:focus-visible]:ring-3">
                            <button
                              type="button"
                              className="block w-full cursor-pointer text-left outline-none after:absolute after:inset-0 after:rounded-4xl"
                              onClick={() => openSources(index)}
                            >
                              <span className="line-clamp-3 h-12 text-xs wrap-break-word">
                                {source.withheld
                                  ? t('conversation.sources.withheldNote')
                                  : source.text}
                              </span>
                            </button>
                            {href ? (
                              <Button
                                variant="link"
                                size="inline"
                                asChild
                                // eslint-disable-next-line shadcn/no-restyle -- a source card's URL row: foreground at rest, primary on hover
                                className="hover:text-primary relative z-10 mt-3.5 max-w-full flex-row justify-start gap-1.5 font-normal text-current underline-offset-2"
                              >
                                <a
                                  href={href}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                >
                                  {source.connector_key ? (
                                    <ConnectorIcon
                                      icon={connectorIconKey(
                                        source.connector_key,
                                      )}
                                      className="text-muted-foreground size-4 shrink-0"
                                    />
                                  ) : (
                                    <FileText className="text-muted-foreground size-4 shrink-0" />
                                  )}
                                  <p
                                    className="mt-0.5 truncate text-xs"
                                    title={href}
                                  >
                                    {href}
                                  </p>
                                </a>
                              </Button>
                            ) : source.connector_name ? (
                              <div className="mt-3.5 flex flex-row items-center gap-1.5">
                                <ConnectorIcon
                                  icon={connectorIconKey(source.connector_key)}
                                  className="text-muted-foreground size-4 shrink-0"
                                />
                                <p
                                  className="mt-0.5 truncate text-xs"
                                  title={source.title}
                                >
                                  {t(
                                    'conversation.sources.fromConnectorTitle',
                                    {
                                      name: source.connector_name,
                                      title: source.title,
                                      interpolation: { escapeValue: false },
                                    },
                                  )}
                                </p>
                              </div>
                            ) : (
                              <div className="mt-3.5 flex flex-row items-center gap-1.5">
                                <FileText className="text-muted-foreground size-4 shrink-0" />
                                <p
                                  className="mt-0.5 truncate text-xs"
                                  title={source.title}
                                >
                                  {source.title}
                                </p>
                              </div>
                            )}
                          </div>
                        </div>
                      );
                    })}
                    {(sources?.length ?? 0) > 3 && (
                      <button
                        type="button"
                        className={cn(
                          'bg-answer-surface text-primary hover:bg-accent hover:text-primary flex h-28 cursor-pointer flex-col-reverse rounded-4xl p-4 text-left outline-none',
                          focusRing,
                        )}
                        onClick={() => openSources()}
                      >
                        <span className="line-clamp-3 h-22 text-xs">
                          {t('conversation.sources.view_more', {
                            count: sources?.length ? sources.length - 3 : 0,
                          })}
                        </span>
                      </button>
                    )}
                  </div>
                </div>
              </div>
            )}
        {research && <ResearchProgress research={research} />}
        {workflow && (
          <WorkflowRunProgress
            workflow={workflow}
            isStreaming={isStreaming}
            hasAnswerText={Boolean(message)}
            requestStep={
              chatRequest.view
                ? {
                    status: shownStatus(chatRequest),
                    asked:
                      chatRequest.detail?.you.asked ??
                      chatRequest.view.you_are_asked,
                    detail:
                      personRequestMode === 'chat'
                        ? requestStepDetail(t, chatRequest, i18n.language)
                        : undefined,
                  }
                : undefined
            }
          />
        )}
        {type === 'ANSWER' && (
          <AnswerFlow
            message={message}
            thought={thought}
            toolCalls={toolCalls}
            segments={segments}
            isStreaming={isStreaming}
            drawingVisual={drawingVisual}
            // A citation pill jumps to a source card, so an answer whose
            // sources are not shown has nothing to cite.
            sourceCount={showSources ? (sources?.length ?? 0) : 0}
            onOpenSource={openSources}
            agentId={agentId}
            messageId={messageId}
            // A research run already narrates itself above; the status line
            // would be a second live indicator away from the point of action.
            suppressStatusLine={
              Boolean(research) ||
              // The step progress above says what is happening until the
              // answer starts.
              (Boolean(isStreaming) &&
                !message &&
                Boolean(workflow?.steps.length))
            }
            artifacts={conversationArtifacts}
            turnArtifacts={turnArtifacts}
            onOpenArtifact={onOpenArtifact}
            renderApproval={(toolCall: ToolCallsType) => (
              // Stretched to the column (see Chat answer column): in the
              // bubble's wrapping flex column a shrink-to-fit card would size
              // to its one-line arguments preview and spill past the column.
              <div className="w-full min-w-0">
                <div className="animate-in fade-in mt-4 mr-5 ml-6 duration-160 ease-out motion-reduce:animate-none">
                  {toolCall.connection_required ? (
                    <ConnectToolCallBar
                      toolCall={toolCall}
                      onToolAction={onToolAction}
                    />
                  ) : (
                    <ToolCallApprovalBar
                      toolCall={toolCall}
                      onToolAction={onToolAction}
                    />
                  )}
                </div>
              </div>
            )}
            renderQuestion={(toolCall: ToolCallsType) => (
              <QuestionBlock
                call={toolCall}
                onAction={onQuestionAction}
                disabled={isStreaming}
              />
            )}
            renderWikiWrite={(toolCall: ToolCallsType, isLive: boolean) => (
              <WikiWriteToolCallCard toolCall={toolCall} isLive={isLive} />
            )}
          />
        )}
        {type === 'ANSWER' && chatRequest.view && (
          // Stretched to the column, as the approval cards are.
          <div className="w-full min-w-0">
            <div className="animate-in fade-in mt-4 mr-5 ml-6 duration-160 ease-out motion-reduce:animate-none">
              <PersonRequestCard
                chat={chatRequest}
                outside={personRequestMode === 'outside'}
              />
            </div>
          </div>
        )}
        {onOpenArtifact && (
          <ArtifactCardList
            items={artifactCards}
            open={companion?.openArtifact}
            onShowAll={
              companion?.openArtifactList
                ? () =>
                    companion.openArtifactList?.(artifactCards, artifactListKey)
                : undefined
            }
            showAllOpen={companion?.openArtifactListKey === artifactListKey}
            onOpen={(item) => onOpenArtifact(openRequest(item))}
            className="mt-3 mr-5 ml-6"
          />
        )}
        {runArtifacts.failed && (
          <EmptyState
            tone="destructive"
            size="sm"
            illustration="none"
            title={t('agents.workflow.artifacts.loadListFailed')}
            onRetry={runArtifacts.retry}
            className="mr-5 ml-6"
          />
        )}
        {failure && (
          // On the answer's ml-6 text column. Without a code the backend's
          // error is often a raw provider exception, so it is mono detail
          // under a readable title; a curated error (it has a code) is
          // written for the user and reads as prose.
          // An answer its user stopped is a note: nothing went wrong.
          <div
            className={cn(
              'animate-in fade-in slide-in-from-bottom-1.5 mr-5 ml-6 self-stretch duration-260 ease-out motion-reduce:animate-none',
              type === 'ANSWER' && 'mt-4',
            )}
          >
            <Alert
              variant={errorCode === 'stopped' ? 'info' : 'destructive'}
              {...(errorCode === 'stopped' && { role: 'note' })}
            >
              <AlertTitle>
                {type === 'ANSWER'
                  ? t('conversation.incompleteTitle')
                  : errorCode === 'stopped'
                    ? t('conversation.stoppedTitle')
                    : t('conversation.failedTitle')}
              </AlertTitle>
              <AlertDescription>
                {/* A div, not a <p>: the fix's busy spinner is a block
                    element. leading-relaxed is what a <p> here gets. */}
                <div
                  className={cn(
                    'leading-relaxed wrap-break-word whitespace-pre-wrap',
                    !errorCode && 'font-mono text-xs',
                  )}
                >
                  {failure}
                  {/* A fix (Add to Knowledge) is a link at the end of
                      the message, in the Alert's colour. */}
                  {errorAction && <> {errorAction}</>}
                </div>
              </AlertDescription>
            </Alert>
          </div>
        )}
        {/* Not drawn while streaming: an empty row's margins made the end of
            the stream shrink the turn, which jolts the chat scroll. */}
        {(message || showsVisual) && (type === 'ERROR' || !isStreaming) && (
          // ml-4 plus each button's own p-2 puts the first glyph on the answer's
          // ml-6 text column.
          <div className="my-2 ml-4 flex flex-wrap justify-start gap-2">
            {type === 'ERROR' ? (
              <>
                <div className="relative block items-center justify-center">
                  {retryBtn}
                </div>
                <div className="relative block items-center justify-center">
                  <CopyButton textToCopy={message ?? ''} />
                </div>
              </>
            ) : (
              <>
                {!isStreaming && (
                  <>
                    {retryBtn}
                    <div className="relative block items-center justify-center">
                      <CopyButton
                        textToCopy={
                          showsVisual
                            ? () =>
                                answerMarkdown(
                                  {
                                    response: message,
                                    thought,
                                    tool_calls: toolCalls,
                                    segments,
                                  },
                                  readVisual,
                                )
                            : (message ?? '')
                        }
                      />
                    </div>
                    {research && message && (
                      <div className="relative block items-center justify-center">
                        <IconButton
                          place="row"
                          label={t('conversation.exportMarkdown')}
                          icon={ACTIONS.download.icon}
                          variant="ghost-muted"
                          onClick={() => {
                            const blob = new Blob([message], {
                              type: 'text/markdown',
                            });
                            const url = URL.createObjectURL(blob);
                            const link = document.createElement('a');
                            link.href = url;
                            link.download = `research-report.md`;
                            link.click();
                            URL.revokeObjectURL(url);
                          }}
                          className="cursor-pointer"
                        />
                      </div>
                    )}
                    {ttsAvailable && message && (
                      <div className="relative block items-center justify-center">
                        <SpeakButton text={message} />
                      </div>
                    )}
                    {handleFeedback && (
                      <>
                        <div className="relative flex items-center justify-center">
                          <IconButton
                            place="row"
                            label={
                              feedback === 'LIKE'
                                ? t('conversation.feedback.removeLike')
                                : t('conversation.feedback.like')
                            }
                            variant="ghost-muted"
                            className="cursor-pointer"
                            onClick={() => {
                              if (feedback === 'LIKE') {
                                handleFeedback?.(null);
                              } else {
                                handleFeedback?.('LIKE');
                              }
                            }}
                          >
                            <ThumbsUp
                              aria-hidden
                              className={cn(
                                feedback === 'LIKE' && 'text-primary',
                              )}
                            />
                          </IconButton>
                        </div>

                        <div className="relative flex items-center justify-center">
                          <IconButton
                            place="row"
                            label={
                              feedback === 'DISLIKE'
                                ? t('conversation.feedback.removeDislike')
                                : t('conversation.feedback.dislike')
                            }
                            variant="ghost-muted"
                            className="cursor-pointer"
                            onClick={() => {
                              if (feedback === 'DISLIKE') {
                                handleFeedback?.(null);
                              } else {
                                handleFeedback?.('DISLIKE');
                              }
                            }}
                          >
                            <ThumbsDown
                              aria-hidden
                              className={cn(
                                feedback === 'DISLIKE' && 'text-destructive',
                              )}
                            />
                          </IconButton>
                        </div>
                      </>
                    )}
                  </>
                )}
              </>
            )}
          </div>
        )}
        {sources && !companion?.openSources && (
          <SidePanel open={isSidebarOpen} onOpenChange={setIsSidebarOpen}>
            <SourcesPanel
              sources={sources}
              answeredAt={answeredAt}
              openIndex={openSourceIndex}
              onOpenIndexChange={setOpenSourceIndex}
            />
          </SidePanel>
        )}
      </div>
    );
  }
  return bubble;
});

export default ConversationBubble;

function ToolCallApprovalBar({
  toolCall,
  onToolAction,
}: {
  toolCall: ToolCallsType;
  onToolAction?: (
    callId: string,
    decision: 'approved' | 'denied',
    comment?: string,
  ) => void;
}) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const [expanded, setExpanded] = useState(false);
  const [comment, setComment] = useState('');
  // The other cards this call's turn waits on (see useTurnApprovals).
  const { undecided, approvable, lastApproval } = useTurnApprovals(
    toolCall.call_id,
  );
  const held = toolCall.local_decision;
  const argPreview = JSON.stringify(shownArguments(toolCall));
  const truncated =
    argPreview.length > 60 ? argPreview.slice(0, 57) + '…' : argPreview;
  const iconKey = connectorIconKey(
    toolCall.connector_key ?? toolCall.tool_name,
  );

  const isRemoteDevice =
    toolCall.tool_name === 'remote_device' && toolCall.device_id;
  const secretRefs = toolCall.secret_refs ?? [];
  // A call that fills in a link secret is approved one at a time, never as a sticky pattern.
  const offerSticky = isRemoteDevice && secretRefs.length === 0;
  // The device learns the command after it completes (see sendToolActions).
  const handleApproveSticky = () => {
    if (!onToolAction) return;
    void dispatch(
      decideToolCall({
        callId: toolCall.call_id,
        decision: 'approved',
        sticky: true,
      }),
    );
  };

  return (
    <>
      <ToolCallCard
        icon={
          // A pause from before the connector fields still gets a built-in
          // service's logo from its tool name.
          iconKey !== 'plug' ? (
            <ConnectorIcon icon={iconKey} className="size-5" />
          ) : (
            <ToolIcon name={toolCall.tool_name} className="size-5" />
          )
        }
        title={toolCallTitle(toolCall, t)}
        meta={
          <span
            className="text-muted-foreground hidden truncate font-mono text-xs md:block"
            title={argPreview}
          >
            {truncated}
          </span>
        }
        state={
          held ? (
            <HeldDecisionBadge decision={held} />
          ) : (
            <StatusTag
              level="warning"
              label={t('conversation.toolApproval.state.approval')}
            />
          )
        }
        actions={
          held ? (
            !held.sent && <UndoDecisionButton callId={toolCall.call_id} />
          ) : (
            <>
              <SplitButton
                place="row"
                label={t('conversation.toolApproval.approve')}
                disabled={Boolean(comment)}
                onClick={() => onToolAction?.(toolCall.call_id, 'approved')}
                menuLabel={t('conversation.toolApproval.approveAlways')}
                options={
                  offerSticky
                    ? [
                        {
                          label: t('conversation.toolApproval.approveAlways'),
                          onClick: handleApproveSticky,
                        },
                      ]
                    : []
                }
              />
              <Button
                place="row"
                type="button"
                variant="ghost"
                onClick={() => {
                  if (expanded && comment) {
                    onToolAction?.(toolCall.call_id, 'denied', comment);
                  } else if (expanded) {
                    onToolAction?.(toolCall.call_id, 'denied');
                  } else {
                    setExpanded(true);
                  }
                }}
              >
                {t('conversation.toolApproval.deny')}
              </Button>
              <IconButton
                place="row"
                label={t('conversation.toolApproval.details')}
                variant="ghost-muted"
                onClick={() => setExpanded(!expanded)}
                aria-expanded={expanded}
              >
                <ChevronDown
                  aria-hidden
                  className={cn(
                    'transition-transform duration-200',
                    expanded && 'rotate-180',
                  )}
                />
              </IconButton>
            </>
          )
        }
      >
        {toolCall.expires_at && <AnswerBy expiresAt={toolCall.expires_at} />}
        {held && undecided > 0 && <WaitingForOthersNote />}
        {secretRefs.length > 0 && (
          <p
            className="text-muted-foreground text-xs"
            data-testid="approval-secret-refs"
          >
            {t('conversation.toolApproval.secretRefs', {
              refs: secretRefs
                .map((ref) => {
                  const label = toolCall.secret_ref_labels?.[ref];
                  return label
                    ? t('conversation.toolApproval.secretRefLabel', {
                        label,
                        ref,
                        interpolation: { escapeValue: false },
                      })
                    : ref;
                })
                .join(', '),
              interpolation: { escapeValue: false },
            })}
          </p>
        )}
        {expanded && !held && (
          <div className="flex flex-col gap-2">
            <p className="text-muted-foreground text-xs font-medium">
              {t('conversation.inlineSteps.arguments')}
            </p>
            <CodeBlock surface="subtle" maxHeight="sm">
              {JSON.stringify(shownArguments(toolCall), null, 2)}
            </CodeBlock>
            <Input
              type="text"
              placeholder={t('conversation.toolApproval.denyReasonPlaceholder')}
              aria-label={t('conversation.toolApproval.denyReasonPlaceholder')}
              size="sm"
              variant="filled"
              value={comment}
              onChange={(e) => setComment(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && comment) {
                  onToolAction?.(toolCall.call_id, 'denied', comment);
                }
              }}
            />
          </div>
        )}
      </ToolCallCard>{' '}
      {onToolAction && lastApproval && approvable > 1 && (
        <Button
          place="row"
          type="button"
          variant="outline"
          disabled={Boolean(comment)}
          onClick={() => {
            void dispatch(approveAllToolCalls({ callId: toolCall.call_id }));
          }}
        >
          {t('conversation.toolApproval.approveAll', {
            formatted: formatCount(approvable),
          })}
        </Button>
      )}
    </>
  );
}

/** The wiki-write step, in the same inline chip language as the other steps. */
export function WikiWriteToolCallCard({
  toolCall,
  isLive,
}: {
  toolCall: ToolCallsType;
  isLive?: boolean;
}) {
  const { t } = useTranslation();
  const path = wikiWritePath(toolCall);
  const actionKey = wikiWriteActionKey(toolCall.action_name);
  const isError = toolCall.status === 'error';
  const namespace = isToolCallRunning(toolCall)
    ? 'wikiWrite.active'
    : 'wikiWrite';
  const label = t(`conversation.${namespace}.${actionKey}`, {
    defaultValue: t(`conversation.${namespace}.edited`),
  });

  return (
    <div className="my-2 mr-5 ml-6 flex min-w-0 items-center gap-2 py-1.5 text-sm">
      <StepIcon call={toolCall} pulse={isLive} wiki />
      <span
        className={cn(
          'shrink-0',
          isLive ? 'shimmer-text' : 'text-muted-foreground',
        )}
      >
        {label}
      </span>
      {path && (
        <code
          className="text-muted-foreground bg-answer-surface min-w-0 truncate rounded-md px-1.5 py-0.5 font-mono text-xs"
          title={path}
        >
          {path}
        </code>
      )}
      {isError && (
        <span className="text-muted-foreground shrink-0 text-xs">
          {t('conversation.wikiWrite.failed')}
        </span>
      )}
    </div>
  );
}
