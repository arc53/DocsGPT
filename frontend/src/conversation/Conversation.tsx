import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate, useParams } from 'react-router-dom';

import userService from '../api/services/userService';
import { canOpenAgentEditor } from '../agents/agentAccess';
import SharedAgentCard from '../agents/SharedAgentCard';
import { Agent } from '../agents/types';
import ErrorBoundary from '../components/ErrorBoundary';
import MessageInput from '../components/MessageInput';
import { agentChatPath, agentEditPathFor } from '../agents/paths';
import { HeroModelSelect } from '../Hero';
import {
  selectAgents,
  selectConversationId,
  selectModelFallback,
  selectSelectedAgent,
  selectSelectedModel,
  selectToken,
  setSelectedAgent,
} from '../preferences/preferenceSlice';
import { AppDispatch } from '../store';
import { ChatCompanionContext } from './chatCompanion';
import { handleSendFeedback } from './conversationHandlers';
import { followItemWorkspace } from './followWorkspace';
import type { WorkspaceItemFields } from '../workspace/itemOrigin';
import { AgentCardSkeleton } from './ChatLoadingSkeleton';
import { useConfirmSkip } from './useConfirmSkip';
import { useToolPauseExpiry } from './useToolPauseExpiry';
import ConversationMessages from './ConversationMessages';
import { MovedSlidersContext, useMovedSliders } from './movedSliders';
import SliderValues from './SliderValues';
import { FEEDBACK, Query } from './conversationModels';
import { pendingQuestionCall, type QuestionAction } from './questionCall';
import { lastShownIndex } from './shownQueries';
import { composerSubmitTarget, resendPlan } from './turnSubmission';
import { ToolCallsType } from './types';
import {
  addQuery,
  expireToolPause,
  fetchAnswer,
  loadConversation,
  resendQuery,
  resetConversation,
  resumeQuestion,
  selectQueries,
  selectStatus,
  decideToolCall,
  updateQuery,
} from './conversationSlice';
import { getSendReadiness } from '../components/message-input/armedSend';
import {
  attachmentsForDraft,
  composerDraftKey,
} from '../components/message-input/composerDraft';
import {
  clearAttachments,
  selectAttachments,
  toSendableAttachments,
} from '../upload/uploadSlice';
import { artifactKind, type OpenArtifactRequest } from './artifactCards';
import ChatCompanionPanel from './ChatCompanionPanel';
import { useChatCompanionSlot } from './useChatCompanionSlot';
import { useChatKey } from './useChatKey';
import { cn } from '@/lib/utils';

export default function Conversation() {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();
  const params = useParams<{
    conversationId?: string;
    agentId?: string;
  }>();
  const urlConversationId = params.conversationId;
  const urlAgentId = params.agentId;
  // ``new`` is treated as empty-chat intent, not a real id to fetch.
  const isNewChatRoute =
    urlConversationId === undefined || urlConversationId === 'new';

  const token = useSelector(selectToken);
  const queries = useSelector(selectQueries);
  const status = useSelector(selectStatus);
  useToolPauseExpiry(queries, status, expireToolPause);
  const conversationId = useSelector(selectConversationId);
  const selectedAgent = useSelector(selectSelectedAgent);
  const selectedModel = useSelector(selectSelectedModel);
  // While the model list can't be loaded, a send can still name the saved
  // choice or leave the instance default to the server, which checks either.
  const modelFallback = useSelector(selectModelFallback);
  const needsModel = !selectedAgent && !selectedModel && !modelFallback;
  const modelRefused =
    queries[lastShownIndex(queries)]?.errorCode === 'model_unavailable';
  const agents = useSelector(selectAgents);
  const draftKey = composerDraftKey({
    token,
    conversationId,
    agentId: urlAgentId,
  });
  const allAttachments = useSelector(selectAttachments);
  // A file another chat is still uploading neither holds nor joins this
  // chat's send.
  const attachments = useMemo(
    () => attachmentsForDraft(allAttachments, draftKey),
    [allAttachments, draftKey],
  );
  const sendableAttachments = useMemo(
    () => toSendableAttachments(attachments),
    [attachments],
  );
  // MessageInput treats a suggestion as a draft while model selection
  // blocks sending. With a model it can queue the send behind an upload.
  const [queuedQuestion, setQueuedQuestion] = useState<string | null>(null);

  const [lastQueryReturnedErr, setLastQueryReturnedErr] =
    useState<boolean>(false);
  const sliders = useMovedSliders();
  const { take: takeSliders, restore: restoreSliders } = sliders;

  // The chat the URL moved to, until it has been applied: while it loads.
  // Not set by a sidebar click, which applies the chat before the URL
  // follows; that chat shows in place of the last one, not a loading one.
  const [urlChat, setUrlChat] = useState<string | null>(() =>
    isNewChatRoute ? null : (urlConversationId ?? null),
  );
  useLayoutEffect(() => {
    setUrlChat(isNewChatRoute ? null : (urlConversationId ?? null));
  }, [urlConversationId, isNewChatRoute]);
  useLayoutEffect(() => {
    if (urlChat !== null && urlChat === conversationId) setUrlChat(null);
  }, [urlChat, conversationId]);
  const isLoadingUrlChat = urlChat !== null && urlChat !== conversationId;

  const fetchAgent = async (id: string): Promise<Agent | null> => {
    if (selectedAgent?.id === id) return selectedAgent;
    try {
      const response = await userService.getAgent(id, token);
      return response.ok ? ((await response.json()) as Agent) : null;
    } catch (err) {
      console.error('Failed to load agent:', err);
      return null;
    }
  };

  // URL → state. Thunk short-circuits when Redux already matches.
  useEffect(() => {
    if (isNewChatRoute) {
      // Skip when nothing to reset; avoids wiping the in-flight stream
      // during the null → assigned-id replace below.
      if (conversationId !== null) {
        dispatch(resetConversation());
      }
      return;
    }
    if (urlConversationId && urlConversationId !== conversationId) {
      dispatch(
        loadConversation({
          id: urlConversationId,
          // A chat opened by its URL from another workspace takes the app
          // there before it applies: the switch closes the open chat, so
          // applied first it would show and then go. The page reloads in
          // the new workspace and finds the chat already open.
          // An agent's chat: the agent resolves before the chat applies, so
          // its card and the messages land in one render. Read on its own,
          // the card landed after the messages and pushed them down.
          resolveAgent: async (data) => {
            await dispatch(
              followItemWorkspace(
                (data as WorkspaceItemFields | null)?.workspace,
              ),
            );
            // A chat without an agent's route has no agent card.
            return urlAgentId ? fetchAgent(urlAgentId) : null;
          },
        }),
      )
        .unwrap()
        .then((result) => {
          if (result.stale) return;
          if (result.data === null) {
            navigate('/c/new', { replace: true });
          }
        })
        .catch(() => navigate('/c/new', { replace: true }));
    }
  }, [urlConversationId, isNewChatRoute]);

  // Agent context follows the URL. ``cancelled`` covers two races:
  // the user switches agents before the fetch resolves, or leaves the
  // agent route entirely; either way the late dispatch must be dropped.
  // Read again once an agent route's chat has applied: if the agent it
  // brought is not the URL's (the read failed, or the URL moved on while it
  // loaded), the URL's is read here. Never flips on a route with no agent.
  const agentChatApplied = Boolean(urlAgentId) && !isLoadingUrlChat;
  const selectedAgentRef = useRef(selectedAgent);
  selectedAgentRef.current = selectedAgent;
  useEffect(() => {
    let cancelled = false;
    if (urlAgentId) {
      // A chat of the agent's that is about to load brings the agent with it.
      if (selectedAgent?.id !== urlAgentId && !isLoadingUrlChat) {
        const selectedAtStart = selectedAgent;
        userService
          .getAgent(urlAgentId, token)
          .then((response) => (response.ok ? response.json() : null))
          .then(async (agent: Agent | null) => {
            if (cancelled) return;
            // A new chat with an agent of another workspace (a link) is
            // started there, or the server refuses it; the page reloads in
            // that workspace. A chat that exists keeps its own.
            if (
              agent &&
              isNewChatRoute &&
              (await dispatch(
                followItemWorkspace((agent as WorkspaceItemFields).workspace),
              ))
            )
              return;
            if (cancelled) return;
            if (agent) dispatch(setSelectedAgent(agent));
            // Not another agent's card under this agent's URL, but a pick
            // made while the read was out stands.
            else if (selectedAgentRef.current === selectedAtStart)
              dispatch(setSelectedAgent(null));
          })
          .catch((err) => {
            if (!cancelled) console.error('Failed to load agent:', err);
          });
      }
    } else if (selectedAgent !== null) {
      dispatch(setSelectedAgent(null));
    }
    return () => {
      cancelled = true;
    };
  }, [urlAgentId, token, agentChatApplied]);

  // State → URL. ``replace`` so Back doesn't return to /c/new and
  // reset the just-streamed chat.
  useEffect(() => {
    if (!isNewChatRoute || !conversationId) return;
    const target = urlAgentId
      ? agentChatPath(urlAgentId, conversationId)
      : `/c/${conversationId}`;
    navigate(target, { replace: true });
  }, [conversationId, isNewChatRoute, urlAgentId]);

  const handleToolAction = useCallback(
    (callId: string, decision: 'approved' | 'denied', comment?: string) => {
      // Held until the turn's other approvals are decided, then sent together.
      void dispatch(decideToolCall({ callId, decision, comment }));
    },
    [dispatch],
  );

  const handleQuestionAction = useCallback(
    (callId: string, action: QuestionAction) => {
      dispatch(resumeQuestion({ callId, action }));
    },
    [dispatch],
  );
  // The latest turn waits on clarifying questions: the composer answers them.
  const waitingQuestion = pendingQuestionCall(queries);
  // An answer continues the original turn on its saved model. A new turn,
  // including a message with files, needs a current selection.
  const answeringQuestion = !!waitingQuestion && !sendableAttachments.length;
  const { confirmSkip, dialog, editConfirmation, skipPauseExpiresAt } =
    useConfirmSkip(
      queries,
      status === 'loading' || isLoadingUrlChat || needsModel,
    );
  // Text by itself answers a waiting question. Files start a new turn.
  const confirmSend = answeringQuestion ? undefined : confirmSkip;

  const lastAutoOpenedArtifactId = useRef<string | null>(null);
  // The mount key the auto-open below last saw; a new one is a chat
  // whose history must not open anything.
  const autoOpenMountKey = useRef<number | null>(null);

  // Switching chats keeps this component mounted (a route change does not
  // remount it), so the per-chat state resets here.
  const conversationMountKey = useChatKey({
    conversationId,
    agentId: urlAgentId,
    queries,
    isNewChatRoute,
  });
  const [resetFor, setResetFor] = useState(conversationMountKey);
  if (resetFor !== conversationMountKey) {
    setResetFor(conversationMountKey);
    setQueuedQuestion(null);
    setLastQueryReturnedErr(false);
  }
  const companion = useChatCompanionSlot(conversationMountKey);
  const { openArtifact } = companion;

  const handleFetchAnswer = useCallback(
    ({
      question,
      index,
      attachmentIds,
      onRefused,
    }: {
      question: string;
      index?: number;
      attachmentIds?: string[];
      onRefused?: () => void;
    }) => {
      dispatch(
        fetchAnswer({
          question,
          indx: index,
          attachmentIds,
          skipPauseExpiresAt,
          onRefused,
        }),
      );
    },
    [dispatch, skipPauseExpiresAt],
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
      const trimmedQuestion = question.trim();
      if (trimmedQuestion === '') return;
      if (needsModel) {
        if (index === undefined) setQueuedQuestion(trimmedQuestion);
        return;
      }

      if (index !== undefined) {
        // Retry/edit of an existing turn: re-send the ids bound to that
        // row — the composer slice was consumed by the original send —
        // unless they went to Knowledge since.
        const plan = resendPlan(queries[index], isRetry);
        if (plan.dropRowAttachments) {
          dispatch(
            updateQuery({
              index,
              query: { attachments: undefined, attachmentsInKnowledge: false },
            }),
          );
        }
        dispatch(
          resendQuery({
            index,
            prompt: trimmedQuestion,
            keepIdempotencyKey: plan.keepIdempotencyKey,
          }),
        );
        handleFetchAnswer({
          question: trimmedQuestion,
          index,
          attachmentIds: plan.attachmentIds,
        });
      } else if (getSendReadiness(attachments).state !== 'ready') {
        // Direct new sends (hero suggestion cards) bypass MessageInput's
        // submit gate. With files still uploading/parsing, sending now
        // would silently drop them — route the question into the composer
        // instead, where the armed-send banner takes over.
        setQueuedQuestion(trimmedQuestion);
      } else {
        const filesAttached = sendableAttachments;

        if (!isRetry)
          dispatch(
            addQuery({
              prompt: trimmedQuestion,
              attachments: filesAttached,
              sliderValues: takeSliders(),
            }),
          );
        // One source of truth: the ids on the wire are exactly the ids
        // the optimistic row displays.
        handleFetchAnswer({
          question: trimmedQuestion,
          index,
          attachmentIds: filesAttached.map((f) => f.id),
          onRefused: restoreSliders,
        });
        // Clears the sent files and drops any failed ones, which never
        // hold a send (nothing is pending here, so nothing else remains).
        if (attachments.length > 0) dispatch(clearAttachments());
      }
    },
    [
      dispatch,
      handleFetchAnswer,
      sendableAttachments,
      attachments,
      queries,
      needsModel,
      takeSliders,
      restoreSliders,
    ],
  );

  const handleFeedback = (query: Query, feedback: FEEDBACK, index: number) => {
    const prevFeedback = query.feedback;
    dispatch(updateQuery({ index, query: { feedback } }));
    handleSendFeedback(
      query.prompt,
      query.response!,
      feedback,
      conversationId as string,
      index,
      token,
    ).catch(() =>
      handleSendFeedback(
        query.prompt,
        query.response!,
        feedback,
        conversationId as string,
        index,
        token,
      ).catch(() =>
        dispatch(updateQuery({ index, query: { feedback: prevFeedback } })),
      ),
    );
  };

  const handleQuestionSubmission = (
    question?: string,
    updated?: boolean,
    indx?: number,
  ) => {
    if (updated === true) {
      handleQuestion({ question: question as string, index: indx });
    } else if (question && status !== 'loading') {
      const target = composerSubmitTarget({
        question,
        queries,
        lastQueryReturnedErr,
        composerFileCount: sendableAttachments.length,
      });
      if (target.kind === 'answer') {
        // What is typed answers the questions; it resumes the paused turn
        // instead of starting a new one.
        handleQuestionAction(target.callId, { answer: question.trim() });
      } else if (target.kind === 'retry') {
        // Different prompt or slider values = new logical action, fresh
        // idempotency key.
        const sliderValues = takeSliders();
        const isRetry = target.samePrompt && !sliderValues;
        if (!isRetry) {
          dispatch(
            updateQuery({
              index: target.index,
              query: {
                prompt: question,
                sliderValues,
              },
            }),
          );
        }
        handleQuestion({
          question,
          isRetry,
          index: target.index,
        });
      } else {
        handleQuestion({
          question,
        });
      }
    }
  };

  const handleKnowledgeAdded = useCallback(
    (index: number) => {
      dispatch(updateQuery({ index, query: { attachmentsInKnowledge: true } }));
    },
    [dispatch],
  );

  useEffect(() => {
    if (queries.length) {
      const last = queries[lastShownIndex(queries)];
      if (last.error) setLastQueryReturnedErr(true);
      if (last.response) setLastQueryReturnedErr(false);
    }
  }, [queries]);

  useEffect(() => {
    const isNotesOrTodoTool = (toolName?: string) => {
      const t = (toolName ?? '').toLowerCase();
      return t === 'notes' || t === 'todo_list' || t === 'todo';
    };

    const findLatestCompletedArtifactCall = (
      items: Query[],
    ): ToolCallsType | null => {
      for (let i = items.length - 1; i >= 0; i -= 1) {
        const calls = items[i].tool_calls ?? [];
        for (let j = calls.length - 1; j >= 0; j -= 1) {
          const call = calls[j];
          if (call.artifact_id && call.status === 'completed') return call;
        }
      }
      return null;
    };

    const found = findLatestCompletedArtifactCall(queries);
    const latest =
      found?.artifact_id && isNotesOrTodoTool(found.tool_name) ? found : null;

    // A chat's existing history (first mount, or another chat loaded)
    // opens nothing. Its latest artifact counts as seen, so the next send
    // does not open it either; only a new one does.
    if (autoOpenMountKey.current !== conversationMountKey) {
      autoOpenMountKey.current = conversationMountKey;
      lastAutoOpenedArtifactId.current = latest?.artifact_id ?? null;
      return;
    }

    if (!latest?.artifact_id) return;
    if (latest.artifact_id === lastAutoOpenedArtifactId.current) return;

    lastAutoOpenedArtifactId.current = latest.artifact_id;
    openArtifact({
      id: latest.artifact_id,
      toolName: latest.tool_name,
      kind: artifactKind({ toolName: latest.tool_name }),
    });
  }, [queries, conversationMountKey, openArtifact]);

  const handleOpenArtifact = useCallback(
    (artifact: OpenArtifactRequest) => {
      lastAutoOpenedArtifactId.current = artifact.id;
      openArtifact(artifact);
    },
    [openArtifact],
  );

  return (
    <ChatCompanionContext.Provider value={companion.context}>
      {dialog}
      <div className="relative flex h-full overflow-hidden">
        <div
          className={cn(
            'relative flex h-full min-h-0 min-w-0 flex-1 flex-col transition-[padding] duration-300 ease-in-out',
            companion.isDocked && 'px-6',
          )}
        >
          <div className="relative min-h-0 flex-1">
            {/* A render crash in the message list must leave the composer
              usable; the boundary resets on conversation switch. */}
            <ErrorBoundary key={conversationMountKey}>
              <MovedSlidersContext.Provider value={sliders.report}>
                <ConversationMessages
                  handleQuestion={(args) =>
                    confirmSkip(() => handleQuestion(args))
                  }
                  handleQuestionSubmission={handleQuestionSubmission}
                  editConfirmation={editConfirmation}
                  needsModel={needsModel}
                  handleFeedback={handleFeedback}
                  // Not the last chat's turns under the URL of the one loading.
                  queries={isLoadingUrlChat ? [] : queries}
                  status={status}
                  showHeroOnEmpty={selectedAgent ? false : true}
                  isLoading={isLoadingUrlChat}
                  starters={selectedAgent?.starters}
                  onOpenArtifact={handleOpenArtifact}
                  onToolAction={handleToolAction}
                  onQuestionAction={handleQuestionAction}
                  isSplitView={companion.isDocked}
                  agentId={selectedAgent?.id}
                  // Same rule as the composer's Knowledge picker: an agent's
                  // sources are its own.
                  canAddToKnowledge={!selectedAgent}
                  onKnowledgeAdded={handleKnowledgeAdded}
                  registerPromptJump={companion.registerPromptJump}
                  headerContent={
                    selectedAgent ? (
                      <div className="flex w-full items-center justify-center py-4">
                        <SharedAgentCard
                          agent={selectedAgent}
                          onEdit={
                            // Only a role that may open the edit page gets Edit.
                            canOpenAgentEditor(selectedAgent, agents)
                              ? () => navigate(agentEditPathFor(selectedAgent))
                              : undefined
                          }
                        />
                      </div>
                    ) : isLoadingUrlChat && urlAgentId ? (
                      // The agent arrives with its chat; hold its card's place.
                      <div className="flex w-full items-center justify-center py-4">
                        <AgentCardSkeleton />
                      </div>
                    ) : undefined
                  }
                />
              </MovedSlidersContext.Provider>
            </ErrorBoundary>
            <div
              className={cn(
                'from-background pointer-events-none absolute bottom-0 left-1/2 h-6 w-full -translate-x-1/2 rounded-t-2xl bg-linear-to-t to-transparent bg-clip-content px-2',
                companion.isDocked
                  ? 'max-w-325'
                  : 'max-w-325 md:w-11/12 lg:w-10/12 xl:w-9/12 2xl:w-8/12',
              )}
            />
          </div>

          {/* One notch narrower than the message column above it, which keeps its
            own width. */}
          <div
            className={cn(
              'z-10 flex h-auto w-full flex-col items-end self-center rounded-2xl py-1',
              companion.isDocked
                ? 'max-w-290'
                : 'max-w-290 md:w-10/12 lg:w-9/12 xl:w-8/12 2xl:w-7/12',
            )}
          >
            {queries.length > 0 &&
              !isLoadingUrlChat &&
              !selectedAgent &&
              !answeringQuestion &&
              (!selectedModel || modelRefused) && (
                <div className="mb-2 w-72 max-w-full self-center">
                  <HeroModelSelect requireChoice={modelRefused} />
                </div>
              )}
            {sliders.values.length > 0 && !answeringQuestion && (
              <SliderValues
                values={sliders.values}
                onRemove={sliders.clear}
                className="mx-2 mb-2 self-start"
              />
            )}
            <div className="flex w-full items-center rounded-full px-2">
              <MessageInput
                confirmSend={confirmSend}
                key={conversationMountKey}
                draftKey={draftKey}
                onSubmit={(text) => {
                  handleQuestionSubmission(text);
                }}
                queuedQuestion={queuedQuestion}
                onQueuedQuestionConsumed={() => setQueuedQuestion(null)}
                loading={status === 'loading'}
                placeholder={
                  waitingQuestion ? t('questions.typeAnswer') : undefined
                }
                // A send now would go to the chat still applied, not the URL's.
                sendBlocked={
                  isLoadingUrlChat || (needsModel && !answeringQuestion)
                }
                usageNotice
                showSourceButton={selectedAgent ? false : true}
                showToolButton={selectedAgent ? false : true}
              />
            </div>

            <p className="text-muted-foreground hidden w-full self-center bg-transparent py-2 text-center text-xs md:inline">
              {t('tagline')}
            </p>
          </div>
        </div>

        <ChatCompanionPanel
          slot={companion}
          conversationId={conversationId}
          queries={queries}
        />
      </div>
    </ChatCompanionContext.Provider>
  );
}
