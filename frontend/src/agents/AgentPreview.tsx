import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import { EmptyState } from '@/components/ui/empty-state';

import MessageInput from '../components/MessageInput';
import { getSendReadiness } from '../components/message-input/armedSend';
import AgentStarters from '../hero/AgentStarters';
import {
  MovedSlidersContext,
  useMovedSliders,
} from '../conversation/movedSliders';
import SliderValues from '../conversation/SliderValues';
import { useToolPauseExpiry } from '../conversation/useToolPauseExpiry';
import ConversationMessages from '../conversation/ConversationMessages';
import { Query } from '../conversation/conversationModels';
import {
  pendingQuestionCall,
  type QuestionAction,
} from '../conversation/questionCall';
import { selectSelectedAgent } from '../preferences/preferenceSlice';
import { AppDispatch } from '../store';
import {
  selectAttachments,
  selectSendableAttachments,
} from '../upload/uploadSlice';
import {
  addQuery,
  expireToolPause,
  fetchPreviewAnswer,
  handlePreviewAbort,
  resendQuery,
  resumePreviewQuestion,
  selectPreviewQueries,
  selectPreviewStatus,
  updateQuery,
} from './agentPreviewSlice';

export default function AgentPreview() {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();

  const queries = useSelector(selectPreviewQueries);
  const status = useSelector(selectPreviewStatus);
  useToolPauseExpiry(queries, status, expireToolPause);
  const selectedAgent = useSelector(selectSelectedAgent);
  const attachments = useSelector(selectAttachments);
  const sendableAttachments = useSelector(selectSendableAttachments);
  // A starter that must wait for pending attachments is parked here;
  // MessageInput consumes it into an armed composer send.
  const [queuedQuestion, setQueuedQuestion] = useState<string | null>(null);

  const [lastQueryReturnedErr, setLastQueryReturnedErr] = useState(false);
  const sliders = useMovedSliders();
  const takeSliders = sliders.take;

  const fetchStream = useRef<any>(null);

  const handleFetchAnswer = useCallback(
    ({ question, index }: { question: string; index?: number }) => {
      fetchStream.current = dispatch(
        fetchPreviewAnswer({ question, indx: index }),
      );
    },
    [dispatch],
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

      if (index !== undefined) {
        if (!isRetry) dispatch(resendQuery({ index, prompt: trimmedQuestion }));
        handleFetchAnswer({ question: trimmedQuestion, index });
      } else if (getSendReadiness(attachments).state !== 'ready') {
        // A starter bypasses MessageInput's submit gate: with files still
        // uploading/parsing, sending now would leave them behind. Route the
        // question into the composer, where the armed-send banner takes over.
        setQueuedQuestion(trimmedQuestion);
      } else {
        if (!isRetry) {
          const newQuery: Query = {
            prompt: trimmedQuestion,
            sliderValues: takeSliders(),
          };
          dispatch(addQuery(newQuery));
        }
        handleFetchAnswer({ question: trimmedQuestion, index: undefined });
      }
    },
    [dispatch, handleFetchAnswer, attachments, takeSliders],
  );

  const handleQuestionAction = useCallback(
    (callId: string, action: QuestionAction) => {
      fetchStream.current = dispatch(resumePreviewQuestion({ callId, action }));
    },
    [dispatch],
  );
  // The latest turn waits on clarifying questions: the composer answers them
  // (not with files attached, which an answer can't carry).
  const waitingQuestion = pendingQuestionCall(queries);
  const answeringQuestion =
    !!waitingQuestion && sendableAttachments.length === 0;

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
    } else if (question && status !== 'loading') {
      const currentInput = question.trim();
      if (answeringQuestion) {
        handleQuestionAction(waitingQuestion.call_id, {
          answer: currentInput,
        });
      } else if (lastQueryReturnedErr && queries.length > 0) {
        const lastQueryIndex = queries.length - 1;
        const sliderValues = takeSliders();
        if (sliderValues)
          dispatch(
            updateQuery({ index: lastQueryIndex, query: { sliderValues } }),
          );
        handleQuestion({
          question: currentInput,
          isRetry: true,
          index: lastQueryIndex,
        });
      } else {
        handleQuestion({
          question: currentInput,
          isRetry: false,
          index: undefined,
        });
      }
    }
  };

  // Closing the drawer unmounts the preview: stop a stream in flight, but
  // keep the chat. The page that hosts the drawer decides when it starts
  // over (New chat, a save, leaving the page).
  useEffect(() => {
    return () => {
      if (fetchStream.current) fetchStream.current.abort();
      handlePreviewAbort();
    };
  }, [dispatch]);

  useEffect(() => {
    if (queries.length > 0) {
      const lastQuery = queries[queries.length - 1];
      setLastQueryReturnedErr(!!lastQuery.error);
    } else setLastQueryReturnedErr(false);
  }, [queries]);
  return (
    <div className="relative h-full w-full">
      <div className="scrollbar-overlay absolute inset-0 bottom-[180px] overflow-hidden px-4 pt-4 [&>div>div]:w-full! [&>div>div]:max-w-none!">
        {queries.length === 0 ? (
          <section className="flex h-full flex-col">
            <div className="flex grow items-center justify-center">
              <EmptyState
                size="sm"
                illustration="none"
                title={t('agents.preview.emptyTitle')}
              />
            </div>
            <AgentStarters
              className="mb-3"
              starters={selectedAgent?.starters}
              onAsk={(question) => handleQuestion({ question })}
            />
          </section>
        ) : (
          <MovedSlidersContext.Provider value={sliders.report}>
            <ConversationMessages
              handleQuestion={handleQuestion}
              handleQuestionSubmission={handleQuestionSubmission}
              queries={queries}
              status={status}
              showHeroOnEmpty={false}
              onQuestionAction={handleQuestionAction}
              // A preview run's rest goes to its run row, not this chat.
              personRequestMode="outside"
            />
          </MovedSlidersContext.Provider>
        )}
      </div>
      <div className="absolute right-0 bottom-0 left-0 flex w-full flex-col gap-4 pb-2">
        <div className="flex w-full flex-col items-start px-4">
          {sliders.values.length > 0 && !answeringQuestion && (
            <SliderValues
              values={sliders.values}
              onRemove={sliders.clear}
              className="mb-2"
            />
          )}
          <MessageInput
            onSubmit={(text) => handleQuestionSubmission(text)}
            queuedQuestion={queuedQuestion}
            onQueuedQuestionConsumed={() => setQueuedQuestion(null)}
            loading={status === 'loading'}
            placeholder={
              waitingQuestion ? t('questions.typeAnswer') : undefined
            }
            showSourceButton={selectedAgent ? false : true}
            showToolButton={selectedAgent ? false : true}
            autoFocus={false}
          />
        </div>
        <p className="text-muted-foreground w-full bg-transparent text-center text-xs md:inline">
          {t('agents.preview.testMessage')}
        </p>
      </div>
    </div>
  );
}
