import { ACTIONS } from '@/components/ui/actions';
import { InlineMessage } from '@/components/ui/inline-message';
import { StatusGlyph } from '@/components/ui/status-mark';
import { ChevronDown, Circle, type LucideIcon, Workflow } from 'lucide-react';
import {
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

import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { Collapsible } from '@/components/ui/collapsible';
import { EmptyState } from '@/components/ui/empty-state';
import { SectionHeader } from '@/components/ui/section-header';
import {
  MessageScroller,
  MessageScrollerButton,
  MessageScrollerContent,
  MessageScrollerItem,
  MessageScrollerProvider,
  MessageScrollerViewport,
} from '@/components/ui/message-scroller';
import { cn } from '@/lib/utils';

import userService from '../../api/services/userService';
import MessageInput from '../../components/MessageInput';
import { getSendReadiness } from '../../components/message-input/armedSend';
import { ChatCompanionContext } from '../../conversation/chatCompanion';
import ConversationBubble from '../../conversation/ConversationBubble';
import { Query } from '../../conversation/conversationModels';
import { curatedErrorText } from '../../conversation/curatedError';
import AgentStarters from '../../hero/AgentStarters';
import { ModelSelect } from '../../Hero';
import type { Model } from '../../models/types';
import { selectToken } from '../../preferences/preferenceSlice';
import { AppDispatch } from '../../store';
import {
  selectAttachments,
  selectSendableAttachments,
} from '../../upload/uploadSlice';
import { usePreviewArtifacts } from '../components/AgentPreviewSheet';
import { RetryConfig, WorkflowEdge, WorkflowNode } from '../types/workflow';
import { NODE_COLORS, NODE_ICONS } from './nodeVisuals';
import {
  addQuery,
  clearQueryRun,
  fetchWorkflowPreviewAnswer,
  handleWorkflowPreviewAbort,
  previewSendBlockReason,
  resendQuery,
  resetWorkflowPreview,
  selectActiveNodeId,
  selectWorkflowExecutionSteps,
  selectWorkflowPreviewQueries,
  selectWorkflowPreviewStatus,
  WorkflowExecutionStep,
  WorkflowQuery,
} from './workflowPreviewSlice';

interface WorkflowData {
  name: string;
  description?: string;
  retry_defaults?: RetryConfig | null;
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
}

interface WorkflowPreviewProps {
  workflowData: WorkflowData;
  /** An unsaved graph has no agent default. Offer a choice if the deployment has none either. */
  chooseModel?: boolean;
  /** A preview runs as the caller. Its explicit steps can use the owner's models. */
  runModels: Model[];
  /** The same owner-scoped display names as the canvas, including hosted aliases. */
  modelNames: Record<string, string>;
  // Saved workflow id (when the draft has been persisted); enables run-artifact
  // listing by persisting a ``workflow_runs`` row for the preview run.
  workflowId?: string | null;
  /** The agent's starters as the builder has them, offered on an empty chat. */
  starters?: string[] | null;
}

/**
 * A step row under an answer, like Reasoning in chat (AnswerFlow): a ghost
 * button whose muted icon sits on the answer's ml-6 column, then the panel it
 * opens in place on that column.
 */
function PreviewStatus({
  status,
  retrying,
}: {
  status: string;
  retrying?: string | null;
}) {
  const { t } = useTranslation();
  switch (status) {
    case 'completed':
      return <StatusGlyph level="success" label={t('actions.done')} />;
    case 'failed':
      return (
        <StatusGlyph
          level="danger"
          label={t('activity.history.status.failed')}
        />
      );
    case 'waiting':
      return (
        <StatusGlyph
          level="warning"
          label={t('activity.history.status.waiting')}
        />
      );
    case 'running':
      return (
        <StatusGlyph
          level="progress"
          label={retrying || t('conversation.inlineSteps.running')}
        />
      );
    default:
      return (
        <StatusGlyph
          level="neutral"
          label={t('conversation.workflow.notStarted')}
        />
      );
  }
}

function StepDisclosure({
  icon: Icon,
  label,
  count,
  isOpen,
  onToggle,
  children,
}: {
  icon: LucideIcon;
  label: string;
  count?: string;
  isOpen: boolean;
  onToggle: () => void;
  children: React.ReactNode;
}) {
  const bodyId = useId();
  return (
    <div className="my-2 flex w-full flex-col">
      <Button
        place="row"
        type="button"
        variant="ghost"
        onClick={onToggle}
        aria-expanded={isOpen}
        aria-controls={bodyId}
        // ml-3.5 plus size sm's own has-[>svg]:px-2.5 puts the icon on the
        // answer's ml-6 text column.
        className="ml-3.5 w-fit max-w-full justify-start"
      >
        <Icon className="text-muted-foreground" aria-hidden />
        <span className="text-muted-foreground min-w-0 truncate">{label}</span>
        {count && (
          <span className="text-muted-foreground/70 font-normal">{count}</span>
        )}
        <ChevronDown
          aria-hidden
          className={cn(
            'text-muted-foreground shrink-0 transition-transform duration-200',
            isOpen && 'rotate-180',
          )}
        />
      </Button>
      <Collapsible open={isOpen} id={bodyId} className="mr-5 ml-6">
        {children}
      </Collapsible>
    </div>
  );
}

/** A summarized step's full values, fetched from the run's saved steps. */
type FullStepValues = { output: unknown; stateDelta: Record<string, unknown> };
type FullStepLoad = 'loading' | 'pending' | 'failed';

export function ExecutionDetails({
  steps,
  nodes,
  isOpen,
  onToggle,
  stepRefs,
  workflowRunId,
  runSaved = true,
}: {
  steps: WorkflowExecutionStep[];
  nodes: WorkflowNode[];
  isOpen: boolean;
  onToggle: () => void;
  stepRefs?: React.RefObject<Map<string, HTMLDivElement>>;
  /** The saved run, when there is one; a summarized step loads its full values from it. */
  workflowRunId?: string;
  /** False for an unsaved draft: its steps are not stored, so nothing can be loaded. */
  runSaved?: boolean;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [fullValues, setFullValues] = useState<Record<number, FullStepValues>>(
    {},
  );
  const [fullLoad, setFullLoad] = useState<Record<number, FullStepLoad>>({});
  const completedSteps = steps.filter(
    (s) => s.status === 'completed' || s.status === 'failed',
  );

  // The stream left a large step's values out; the run's saved steps keep them.
  const loadFullStep = async (stepIndex: number) => {
    if (!workflowRunId) return;
    setFullLoad((prev) => ({ ...prev, [stepIndex]: 'loading' }));
    try {
      const response = await userService.getWorkflowRunStep(
        workflowRunId,
        stepIndex,
        token,
      );
      if (response.status === 409) {
        setFullLoad((prev) => ({ ...prev, [stepIndex]: 'pending' }));
        return;
      }
      if (!response.ok) throw new Error(String(response.status));
      const body = await response.json();
      setFullValues((prev) => ({
        ...prev,
        [stepIndex]: {
          output: body.step?.output,
          stateDelta: body.step?.state_delta ?? {},
        },
      }));
      setFullLoad((prev) => {
        const next = { ...prev };
        delete next[stepIndex];
        return next;
      });
    } catch {
      setFullLoad((prev) => ({ ...prev, [stepIndex]: 'failed' }));
    }
  };

  if (completedSteps.length === 0) return null;

  const formatValue = (value: unknown): string => {
    if (typeof value === 'string') return value;
    if (value === undefined) return '';
    const formatted = JSON.stringify(value, null, 2);
    return formatted ?? String(value);
  };

  return (
    <StepDisclosure
      icon={Workflow}
      label={t('agents.workflow.preview.executionDetails')}
      count={t('agents.workflow.preview.stepCount', {
        count: completedSteps.length,
      })}
      isOpen={isOpen}
      onToggle={onToggle}
    >
      <div className="flex flex-col gap-2 pt-1">
        {completedSteps.map((step, stepIndex) => {
          const node = nodes.find((n) => n.id === step.nodeId);
          const displayName =
            node?.title || node?.data?.title || step.nodeTitle;
          const StepIcon = NODE_ICONS[step.nodeType] || Circle;
          const full =
            step.stepIndex !== undefined
              ? fullValues[step.stepIndex]
              : undefined;
          const load =
            step.stepIndex !== undefined ? fullLoad[step.stepIndex] : undefined;
          // A summarized step streamed a preview and key names, an omitted one
          // nothing; either can load its full values from the saved run.
          const partial = !full && (step.summarized || step.outputOmitted);
          const canLoadFull =
            partial &&
            runSaved &&
            Boolean(workflowRunId) &&
            step.stepIndex !== undefined;
          const stepOutput = full
            ? full.output
            : step.outputTruncated
              ? `${step.outputPreview ?? ''}…`
              : step.output;
          const stepDelta = full ? full.stateDelta : step.stateDelta;
          const stateVars: [string, unknown][] = stepDelta
            ? Object.entries(stepDelta).filter(
                ([key]) => !['query', 'chat_history'].includes(key),
              )
            : [];
          const keyOnlyVars =
            !full && !stepDelta
              ? (step.stateKeysChanged ?? []).filter(
                  (key) => !['query', 'chat_history'].includes(key),
                )
              : [];

          const truncateText = (text: string, maxLength: number) => {
            if (text.length <= maxLength) return text;
            return text.slice(0, maxLength) + '...';
          };
          const hasOutput =
            stepOutput !== undefined &&
            stepOutput !== null &&
            formatValue(stepOutput) !== '';
          const formattedOutput = hasOutput ? formatValue(stepOutput) : '';

          // A step is a place you read inside: a subtle panel on the
          // drawer's background, with its output in a filled well.
          return (
            <Card
              key={step.nodeId}
              ref={(el: HTMLDivElement | null) => {
                if (el && stepRefs) stepRefs.current.set(step.nodeId, el);
              }}
              variant="subtle"
              tone={step.status === 'failed' ? 'destructive' : 'default'}
              padding="sm"
            >
              <div className="flex items-center gap-2">
                <PreviewStatus status={step.status} />
                <span className="text-muted-foreground flex size-5 shrink-0 items-center justify-center text-xs font-medium">
                  {stepIndex + 1}.
                </span>
                <StepIcon
                  aria-hidden
                  className={cn(
                    'size-3 shrink-0',
                    NODE_COLORS[step.nodeType] || NODE_COLORS.state,
                  )}
                />
                <span
                  className="text-foreground min-w-0 truncate font-medium"
                  title={displayName}
                >
                  {displayName}
                </span>
              </div>
              {step.attempts && step.attempts > 1 && (
                <p className="text-muted-foreground text-xs">
                  {t('agents.workflow.preview.attempts', {
                    count: step.attempts,
                  })}
                </p>
              )}
              {step.items && (
                <p className="text-muted-foreground text-xs">
                  {t('agents.workflow.preview.loopItems', {
                    done: step.items.done,
                    total: step.items.total,
                  })}
                  {step.items.failed > 0 &&
                    ` · ${t('agents.workflow.preview.loopItemsFailed', {
                      count: step.items.failed,
                    })}`}
                </p>
              )}
              {hasOutput && (
                <Card
                  variant="filled"
                  padding="sm"
                  className={cn(full && 'max-h-80 overflow-y-auto')}
                >
                  <p className="wrap-break-word whitespace-pre-wrap">
                    <span className="text-muted-foreground font-medium">
                      {t('agents.workflow.preview.outputLabel')}{' '}
                    </span>
                    <span className="text-foreground">
                      {full
                        ? formattedOutput
                        : truncateText(formattedOutput, 300)}
                    </span>
                  </p>
                </Card>
              )}
              {step.outputOmitted && !full && (
                <p className="text-muted-foreground text-xs">
                  {t('agents.workflow.preview.outputNotStreamed')}
                </p>
              )}
              {step.error && (
                <p
                  role="status"
                  className="text-foreground text-sm wrap-break-word whitespace-pre-wrap"
                >
                  {t('agents.workflow.preview.errorLabel')} {step.error}
                </p>
              )}
              {stateVars.length > 0 && (
                <div className="flex flex-wrap gap-2">
                  {stateVars.map(([key, value]) => (
                    <Badge key={key} variant="neutral" className="font-mono">
                      <span className="max-w-[100px] truncate">{key}:</span>
                      <span
                        className="text-foreground max-w-[200px] truncate"
                        title={formatValue(value)}
                      >
                        {truncateText(formatValue(value), 50)}
                      </span>
                    </Badge>
                  ))}
                </div>
              )}
              {keyOnlyVars.length > 0 && (
                <div className="flex flex-wrap gap-2">
                  {keyOnlyVars.map((key) => (
                    <Badge key={key} variant="neutral" className="font-mono">
                      <span className="max-w-[200px] truncate">{key}</span>
                    </Badge>
                  ))}
                </div>
              )}
              {partial && !runSaved && (
                <p className="text-muted-foreground text-xs">
                  {t('agents.workflow.preview.fullOutputUnsaved')}
                </p>
              )}
              {canLoadFull && (
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    place="row"
                    variant="ghost"
                    loading={load === 'loading'}
                    onClick={() => loadFullStep(step.stepIndex as number)}
                  >
                    <ACTIONS.preview.icon aria-hidden />
                    {t('agents.workflow.preview.showFullOutput')}
                  </Button>
                  {load === 'pending' && (
                    <span className="text-muted-foreground text-xs">
                      {t('agents.workflow.preview.fullOutputPending')}
                    </span>
                  )}
                  {load === 'failed' && (
                    <InlineMessage level="danger">
                      {t('agents.workflow.preview.fullOutputFailed')}
                    </InlineMessage>
                  )}
                </div>
              )}
            </Card>
          );
        })}
      </div>
    </StepDisclosure>
  );
}

export function WorkflowMiniMap({
  nodes,
  modelNames = {},
  activeNodeId,
  executionSteps,
  onNodeClick,
}: {
  nodes: WorkflowNode[];
  modelNames?: Record<string, string>;
  activeNodeId: string | null;
  executionSteps: WorkflowExecutionStep[];
  onNodeClick?: (nodeId: string) => void;
}) {
  const { t } = useTranslation();
  const getNodeDisplayName = (node: WorkflowNode) => {
    if (node.type === 'start') return t('agents.workflow.nodes.start');
    if (node.type === 'end') return t('agents.workflow.nodes.end');
    return node.title || node.data?.title || node.type;
  };

  const getNodeSubtitle = (
    node: WorkflowNode,
    step?: WorkflowExecutionStep,
  ) => {
    // The preview receives no recipient details for an Ask a Person request.
    if (step?.status === 'waiting') return t('activity.history.status.waiting');
    if (step?.status === 'running' && step.attempt) {
      return step.maxAttempts
        ? t('agents.workflow.preview.retryingOf', {
            attempt: step.attempt,
            total: step.maxAttempts,
          })
        : t('agents.workflow.preview.retrying', { attempt: step.attempt });
    }
    const parts: string[] = [];
    if (step?.status === 'failed')
      parts.push(t('activity.history.status.failed'));
    if (node.type === 'loop' && step?.items) {
      parts.push(
        t('agents.workflow.preview.loopItems', {
          done: step.items.done,
          total: step.items.total,
        }),
      );
    }
    const modelId = node.data?.model_id;
    if (node.type === 'agent' && modelId) {
      parts.push(
        modelNames[modelId] ||
          (modelId === 'docsgpt-local'
            ? t('conversation.models.hostedDocsGPT')
            : modelId),
      );
    }
    return parts.join(' · ');
  };

  const executedOrder = new Map(executionSteps.map((s, i) => [s.nodeId, i]));
  const startNode = nodes.find((node) => node.type === 'start');
  const visibleNodeIds = new Set(executionSteps.map((step) => step.nodeId));
  if (activeNodeId) {
    visibleNodeIds.add(activeNodeId);
  }
  if (startNode) {
    visibleNodeIds.add(startNode.id);
  }

  const sortedNodes = nodes
    .filter((node) => visibleNodeIds.has(node.id))
    .sort((a, b) => {
      if (a.type === 'start') return -1;
      if (b.type === 'start') return 1;

      const aIdx = executedOrder.get(a.id);
      const bIdx = executedOrder.get(b.id);
      if (aIdx !== undefined && bIdx !== undefined) return aIdx - bIdx;
      if (aIdx !== undefined) return -1;
      if (bIdx !== undefined) return 1;
      return (a.position?.y || 0) - (b.position?.y || 0);
    });

  return (
    <div className="flex flex-col gap-1">
      {sortedNodes.map((node, index) => {
        const step = executionSteps.find((s) => s.nodeId === node.id);
        const status = step?.status ?? 'pending';
        const subtitle = getNodeSubtitle(node, step);
        const hasStepData = status === 'completed' || status === 'failed';
        const NodeIcon = NODE_ICONS[node.type] || Circle;
        const isActive = node.id === activeNodeId;
        return (
          <div key={node.id} className="relative">
            {index < sortedNodes.length - 1 && (
              <div className="bg-border absolute top-12 left-4 h-3 w-0.5" />
            )}

            <Button
              place="row"
              type="button"
              variant="outline"
              onClick={() => hasStepData && onNodeClick?.(node.id)}
              disabled={!hasStepData}
              /* eslint-disable shadcn/no-restyle --
                 Minimap needs a selection ring and unfaded disabled nodes. Only a failed step has a danger tint. */
              className={cn(
                'h-12 w-full justify-start disabled:opacity-100',
                isActive && 'ring-primary ring-2',
                status === 'failed' &&
                  'border-destructive/50 bg-destructive/10 hover:bg-destructive/10 dark:border-destructive/50 dark:bg-destructive/10 dark:hover:bg-destructive/10',
              )}
              /* eslint-enable shadcn/no-restyle */
            >
              <PreviewStatus
                status={status}
                retrying={step?.attempt ? subtitle : null}
              />
              <div
                className={cn(
                  'flex size-5 shrink-0 items-center justify-center rounded-full',
                  NODE_COLORS[node.type] || NODE_COLORS.state,
                )}
              >
                <NodeIcon className="size-3.5" />
              </div>
              <div className="min-w-0 flex-1 text-left">
                <div
                  className="text-foreground truncate font-medium"
                  title={getNodeDisplayName(node)}
                >
                  {getNodeDisplayName(node)}
                </div>
                {subtitle && (
                  <div
                    className="text-muted-foreground truncate text-xs"
                    title={subtitle}
                  >
                    {subtitle}
                  </div>
                )}
              </div>
            </Button>
          </div>
        );
      })}
    </div>
  );
}

export default function WorkflowPreview({
  workflowData,
  workflowId,
  starters,
  chooseModel = false,
  runModels,
  modelNames,
}: WorkflowPreviewProps) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();

  const [runModelId, setRunModelId] = useState<string>();
  const [refusedModels, setRefusedModels] = useState<string[]>([]);
  const submittedModelId = useRef<string | undefined>(undefined);
  const availableModels = runModels.filter(
    (model) => !refusedModels.includes(model.id),
  );
  const runModel =
    availableModels.find((model) => model.id === runModelId) ?? null;
  // Don't silently resume using a removed id if it is listed again later.
  if (runModelId && !runModel) setRunModelId(undefined);
  const previewModelId = runModel?.id;
  const showModelPicker = chooseModel || !!runModel || refusedModels.length > 0;
  const needsModel = showModelPicker && !previewModelId;
  const queries = useSelector(selectWorkflowPreviewQueries) as WorkflowQuery[];
  const status = useSelector(selectWorkflowPreviewStatus);
  const executionSteps = useSelector(selectWorkflowExecutionSteps);
  const activeNodeId = useSelector(selectActiveNodeId);
  const sendableAttachments = useSelector(selectSendableAttachments);
  const hasCompletedAttachment = sendableAttachments.length > 0;
  const attachments = useSelector(selectAttachments);
  // Starters can seed an empty draft while awaiting a model, or queue
  // behind an upload once a model is set.
  const [queuedQuestion, setQueuedQuestion] = useState<string | null>(null);

  const lastQuery = queries.at(-1);
  const [sendBlockedMessage, setSendBlockedMessage] = useState<string | null>(
    null,
  );
  const [openDetailsIndex, setOpenDetailsIndex] = useState<number | null>(null);
  // Artifacts open inside the preview drawer (AgentPreviewSheet).
  const previewArtifacts = usePreviewArtifacts();
  const artifactCompanion = useMemo(
    () =>
      previewArtifacts
        ? {
            openArtifact: previewArtifacts.shown,
            openArtifactList: previewArtifacts.openArtifactList,
            openArtifactListKey: previewArtifacts.listKey,
            syncArtifactList: previewArtifacts.syncArtifactList,
          }
        : null,
    [previewArtifacts],
  );

  const fetchStream = useRef<{ abort: () => void } | null>(null);
  const stepRefs = useRef<Map<string, HTMLDivElement>>(new Map());

  const scrollToStep = useCallback(
    (nodeId: string) => {
      const lastQueryIndex = queries.length - 1;
      if (lastQueryIndex >= 0) {
        setOpenDetailsIndex(lastQueryIndex);
        setTimeout(() => {
          const stepEl = stepRefs.current.get(nodeId);
          if (stepEl) {
            stepEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
        }, 100);
      }
    },
    [queries.length],
  );

  const handleFetchAnswer = useCallback(
    ({ question, index }: { question: string; index?: number }) => {
      submittedModelId.current = previewModelId;
      const promise = dispatch(
        fetchWorkflowPreviewAnswer({
          question,
          workflowData,
          modelId: previewModelId,
          indx: index,
          workflowId,
        }),
      );
      fetchStream.current = promise;
    },
    [dispatch, workflowData, workflowId, previewModelId],
  );

  const handleQuestion = useCallback(
    ({
      question,
      isRetry = false,
      index = undefined,
    }: {
      question: string;
      isRetry?: boolean;
      index?: number;
    }) => {
      // An unsaved draft can't bridge uploaded documents into the run (no
      // persisted workflow_id), so block the send rather than run with the docs
      // silently dropped. The uploads are kept (not cleared) for a retry after
      // the workflow is saved.
      const blockReason = previewSendBlockReason(
        workflowId,
        hasCompletedAttachment,
      );
      if (blockReason) {
        setSendBlockedMessage(blockReason);
        return;
      }
      setSendBlockedMessage(null);

      const trimmedQuestion = question.trim();
      // Doc-driven nodes read ``input_documents`` rather than the query, so an
      // attachment-only run is allowed to proceed with an empty question.
      if (trimmedQuestion === '' && !hasCompletedAttachment) return;
      if (needsModel) {
        if (index === undefined) setQueuedQuestion(trimmedQuestion);
        return;
      }

      if (isRetry) {
        dispatch(clearQueryRun({ index: index ?? queries.length - 1 }));
      }
      if (index !== undefined) {
        if (!isRetry) dispatch(resendQuery({ index, prompt: trimmedQuestion }));
        handleFetchAnswer({ question: trimmedQuestion, index });
      } else if (getSendReadiness(attachments).state !== 'ready') {
        // A starter bypasses MessageInput's submit gate: with files still
        // uploading/parsing, sending now would leave them behind. Route the
        // question into the composer, where the armed-send banner takes over
        // (and the draft block above still applies when it flushes).
        setQueuedQuestion(trimmedQuestion);
      } else {
        if (!isRetry) {
          const newQuery: Query = { prompt: trimmedQuestion };
          dispatch(addQuery(newQuery));
        }
        handleFetchAnswer({ question: trimmedQuestion, index: undefined });
      }
    },
    [
      dispatch,
      handleFetchAnswer,
      needsModel,
      hasCompletedAttachment,
      workflowId,
      queries,
      attachments,
    ],
  );

  // Clear the block message once it no longer applies (the workflow was saved,
  // or the attachments were removed) so a stale warning doesn't linger.
  useEffect(() => {
    if (workflowId || !hasCompletedAttachment) setSendBlockedMessage(null);
  }, [workflowId, hasCompletedAttachment]);

  const handleQuestionSubmission = (
    question?: string,
    updated?: boolean,
    indx?: number,
  ) => {
    if (updated === true && question !== undefined && indx !== undefined) {
      handleQuestion({
        question,
        index: indx,
        isRetry: false,
      });
    } else if ((question || hasCompletedAttachment) && status !== 'loading') {
      const currentInput = (question ?? '').trim();
      // Only retry the same question. A different prompt or a new file
      // starts its own run and leaves the failed preview available to inspect.
      const retry = Boolean(
        lastQuery?.error &&
        lastQuery.prompt === currentInput &&
        !attachments.length,
      );
      handleQuestion({
        question: currentInput,
        isRetry: retry,
        index: retry ? queries.length - 1 : undefined,
      });
    }
  };

  useEffect(() => {
    dispatch(resetWorkflowPreview());
    return () => {
      if (fetchStream.current) fetchStream.current.abort();
      handleWorkflowPreviewAbort();
      dispatch(resetWorkflowPreview());
    };
  }, [dispatch]);

  useEffect(() => {
    // The builder's list can outlive a model. Retire the model we sent,
    // even if the picker has since moved on to a different one.
    const submitted = submittedModelId.current;
    if (lastQuery?.errorCode === 'model_unavailable' && submitted) {
      submittedModelId.current = undefined;
      setRefusedModels((ids) => [...ids, submitted]);
    }
  }, [lastQuery]);

  const lastQuerySteps = lastQuery?.executionSteps ?? [];

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex min-h-0 flex-1">
        <div className="border-border flex w-64 shrink-0 flex-col border-r">
          <div className="flex items-center justify-between px-4 py-3">
            <SectionHeader
              as="h3"
              size="sm"
              title={t('agents.workflow.preview.minimapHeading')}
            />
          </div>
          <div className="flex-1 overflow-y-auto p-3">
            <WorkflowMiniMap
              nodes={workflowData.nodes}
              modelNames={modelNames}
              activeNodeId={activeNodeId}
              executionSteps={
                lastQuerySteps.length > 0 ? lastQuerySteps : executionSteps
              }
              onNodeClick={scrollToStep}
            />
          </div>
        </div>

        <div className="flex min-w-0 flex-1 flex-col">
          <div className="relative min-h-0 flex-1">
            {queries.length === 0 ? (
              // The starters sit down by the composer, as in the agent preview.
              <section className="flex h-full flex-col px-4">
                <div className="flex grow items-center justify-center">
                  <EmptyState
                    size="sm"
                    illustration="none"
                    title={t('agents.workflow.preview.emptyTitle')}
                  />
                </div>
                <AgentStarters
                  className="mb-3"
                  starters={starters}
                  onAsk={(question) => handleQuestionSubmission(question)}
                />
              </section>
            ) : (
              <ChatCompanionContext.Provider value={artifactCompanion}>
                <MessageScrollerProvider autoScroll>
                  <MessageScroller>
                    <MessageScrollerViewport className="px-4 pt-4">
                      <MessageScrollerContent className="w-full">
                        {queries.map((query, index) => {
                          const querySteps = query.executionSteps || [];
                          const hasResponse = !!(query.response || query.error);
                          const isLastQuery = index === queries.length - 1;
                          const isStreamingLastQuery =
                            status === 'loading' && isLastQuery;
                          const shouldShowThought =
                            !isStreamingLastQuery && Boolean(query.thought);
                          const isOpen =
                            openDetailsIndex === index ||
                            (!hasResponse &&
                              isLastQuery &&
                              querySteps.length > 0);
                          const hasAnswerBubble =
                            !!query.response ||
                            shouldShowThought ||
                            !!query.tool_calls ||
                            !!query.personRequest;
                          const hasResponseItem =
                            querySteps.length > 0 ||
                            !!query.workflowRunId ||
                            hasAnswerBubble ||
                            !!query.error;
                          const errorText =
                            query.error &&
                            curatedErrorText(
                              t,
                              query.error,
                              query.errorCode,
                              query.errorParams,
                              { hasPart: Boolean(query.response) },
                            );

                          return (
                            <Fragment key={index}>
                              <MessageScrollerItem
                                messageId={`q-${index}`}
                                scrollAnchor
                              >
                                <ConversationBubble
                                  className={index === 0 ? 'mt-5' : ''}
                                  message={query.prompt}
                                  type="QUESTION"
                                  needsModel={needsModel}
                                  handleUpdatedQuestionSubmission={
                                    handleQuestionSubmission
                                  }
                                  questionNumber={index}
                                />
                              </MessageScrollerItem>

                              {hasResponseItem && (
                                <MessageScrollerItem messageId={`a-${index}`}>
                                  {/* Execution Details */}
                                  {querySteps.length > 0 && (
                                    <ExecutionDetails
                                      workflowRunId={query.workflowRunId}
                                      runSaved={
                                        query.workflowRunSaved !== false
                                      }
                                      steps={querySteps}
                                      nodes={workflowData.nodes}
                                      isOpen={isOpen}
                                      onToggle={() =>
                                        setOpenDetailsIndex(
                                          openDetailsIndex === index
                                            ? null
                                            : index,
                                        )
                                      }
                                      stepRefs={
                                        isLastQuery ? stepRefs : undefined
                                      }
                                    />
                                  )}
                                  {/* Response bubble */}
                                  {/* A run with no answer yet shows its
                                    files once it ends; while it streams the
                                    execution details are its live status. */}
                                  {(hasAnswerBubble ||
                                    (query.workflowRunId &&
                                      !isStreamingLastQuery)) && (
                                    <ConversationBubble
                                      className="mb-7"
                                      message={query.response}
                                      error={
                                        query.response ? errorText : undefined
                                      }
                                      errorCode={query.errorCode}
                                      type="ANSWER"
                                      thought={
                                        shouldShowThought
                                          ? query.thought
                                          : undefined
                                      }
                                      sources={query.sources}
                                      toolCalls={query.tool_calls}
                                      workflowRunId={query.workflowRunId}
                                      personRequest={query.personRequest}
                                      // The rest of a preview run goes to its
                                      // run row: here it only waits.
                                      personRequestMode="outside"
                                      onOpenArtifact={
                                        previewArtifacts?.openArtifact
                                      }
                                      feedback={query.feedback}
                                      isStreaming={isStreamingLastQuery}
                                    />
                                  )}

                                  {/* Error bubble: after a part of the
                                    answer, the answer's own says it. */}
                                  {errorText && !query.response && (
                                    <ConversationBubble
                                      className="mb-7"
                                      message={errorText}
                                      errorCode={query.errorCode}
                                      type="ERROR"
                                    />
                                  )}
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
              </ChatCompanionContext.Provider>
            )}
          </div>
          <div className="flex w-full flex-col gap-2 px-4 pt-2 pb-4">
            {sendBlockedMessage && (
              <Alert variant="destructive">
                <AlertDescription>{t(sendBlockedMessage)}</AlertDescription>
              </Alert>
            )}
            {showModelPicker && (
              <ModelSelect
                availableModels={availableModels}
                selectedModel={runModel}
                onSelect={(model) => setRunModelId(model.id)}
              />
            )}
            <MessageInput
              attachmentModel={runModel}
              sendBlocked={needsModel}
              onSubmit={(text) => handleQuestionSubmission(text)}
              queuedQuestion={queuedQuestion}
              onQueuedQuestionConsumed={() => setQueuedQuestion(null)}
              loading={status === 'loading'}
              showSourceButton={false}
              showToolButton={false}
              autoFocus={true}
              allowSendWithoutText={true}
            />
          </div>
        </div>
      </div>
    </div>
  );
}
