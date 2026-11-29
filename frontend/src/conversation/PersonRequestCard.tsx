import type { TFunction } from 'i18next';
import { ChevronDown, Hourglass, UserCheck } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Alert, AlertDescription } from '../components/ui/alert';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import { IconButton } from '../components/ui/icon-button';
import ConfirmationModal from '../modals/ConfirmationModal';
import type { ActiveState } from '../models/misc';
import { askedLabel } from '../agents/workflow/askPersonConfig';
import { RequestFields, useAnswerForm } from '../personRequests/answerForm';
import type {
  ChatRequestView,
  RunEndedReason,
} from '../personRequests/chatRequest';
import {
  NO_ESCAPE,
  SAID_BY_STATE,
  waitingForLabel,
  whenText,
} from '../personRequests/format';
import RequestTile from '../personRequests/RequestTile';
import type { PersonRequestStatus } from '../personRequests/types';
import type { ChatRequest } from '../personRequests/useChatRequest';
import type { RequestRefusal } from '../personRequests/usePersonRequest';
import { formatDeadline, intlLocale } from '../utils/dateTimeUtils';
import { cn } from '@/lib/utils';
import ToolCallCard from './ToolCallCard';

/** Ends of a run that stopped at its step for a reason other than the request's own. */
const FAILED_ENDS: ReadonlySet<string> = new Set<RunEndedReason>([
  'payer_left',
  'payer_out_of_allowance',
  'resume_failed',
]);

/** The request's status as shown: an open one past its deadline has expired. */
export function shownStatus(chat: ChatRequest): PersonRequestStatus {
  const status = chat.view?.status ?? 'open';
  return status === 'open' && !chat.waiting ? 'expired' : status;
}

/**
 * Who a request waits for: "Waiting for Admins of Customer Support", or the
 * one person, or "lena@… and 2 more".
 *
 * Args:
 *   t: The translator.
 *   view: The request.
 */
export function waitingText(t: TFunction, view: ChatRequestView): string {
  const asked = view.asked ?? [];
  const mode = view.ask?.mode ?? null;
  const role = view.ask?.role === 'editor' ? 'editor' : 'admin';
  const team = view.workspace?.id ? view.workspace.name : '';
  if (mode === 'roles' && team && asked.length !== 1) {
    return t('conversation.personRequest.waitingForTeam', {
      ...NO_ESCAPE,
      who: askedLabel(t, { mode: 'roles', role, people: [] }),
      team,
    });
  }
  return waitingForLabel(t, {
    mode,
    role: view.ask?.role ?? null,
    asked,
    count: asked.length,
  });
}

/**
 * What happened to a settled request, in a few words: "You answered
 * “Approve” at 14:32", "dana@… answered “Approve” at 14:32", "Nobody
 * answered in time", "Cancelled at 14:40".
 *
 * Args:
 *   t: The translator.
 *   view: The request.
 *   status: Its shown status (not open).
 *   byYou: The person looking answered it.
 *   language: The UI language.
 */
export function settledText(
  t: TFunction,
  view: ChatRequestView,
  status: PersonRequestStatus,
  byYou: boolean,
  language: string,
): string {
  if (status === 'answered') {
    const values = {
      ...NO_ESCAPE,
      answer: view.answer?.label ?? view.answer?.id ?? '',
      time: whenText(view.answered_at ?? view.closed_at, language),
    };
    return byYou
      ? t('personRequests.answeredByYou', values)
      : t('personRequests.answeredBy', {
          ...values,
          name: view.answered_by?.label ?? '',
        });
  }
  if (status === 'cancelled') {
    const time = whenText(view.closed_at, language);
    return time
      ? t('conversation.personRequest.cancelledAt', { ...NO_ESCAPE, time })
      : t('personRequests.cancelled');
  }
  return t('conversation.personRequest.noAnswer');
}

/**
 * The step's line in the run's step list: who it waits for and until when,
 * or what happened to it.
 *
 * Args:
 *   t: The translator.
 *   chat: The request, kept current.
 *   language: The UI language.
 */
export function requestStepDetail(
  t: TFunction,
  chat: ChatRequest,
  language: string,
): string {
  const view = chat.view;
  if (!view) return '';
  const status = shownStatus(chat);
  if (status !== 'open') {
    const byYou =
      Boolean(chat.readerId) && view.answered_by?.user_id === chat.readerId;
    return settledText(t, view, status, byYou, language);
  }
  const who = view.you_are_asked
    ? t('conversation.personRequest.needsYourAnswer')
    : view.asked
      ? waitingText(t, view)
      : '';
  const until = view.deadline
    ? t('personRequests.answerBy', {
        ...NO_ESCAPE,
        time: formatDeadline(view.deadline, intlLocale(language)),
      })
    : '';
  return [who, until].filter(Boolean).join(' · ');
}

/**
 * The request a workflow run stopped at, in the chat (H5). The person
 * chatting, when asked, gets a card with one button per answer and Details
 * for the author's fields and a comment; otherwise a quiet card names who is
 * asked and until when, with Cancel request for the person who started the
 * run. Settled, it folds into a record line ("dana@… answered “Approve” at
 * 14:32", the comment, and why the run stopped there if it did). An outside
 * caller (a share, a public link, a preview) only learns that the run waits.
 *
 * Args:
 *   chat: `useChatRequest`'s state.
 *   outside: Show only the wait, whatever the view holds.
 */
export default function PersonRequestCard({
  chat,
  outside = false,
}: {
  chat: ChatRequest;
  outside?: boolean;
}) {
  const view = chat.view;
  if (!view) return null;
  const status = shownStatus(chat);
  if (outside || !view.id || typeof view.you_are_asked !== 'boolean') {
    return status === 'open' ? <OutsideLine /> : null;
  }
  return <ChatRequestCard chat={chat} view={view} status={status} />;
}

/** What an outside caller sees: the run waits for someone. */
function OutsideLine() {
  const { t } = useTranslation();
  return (
    <div
      className="my-2 mr-5 ml-6 flex min-w-0 items-start gap-2 text-sm"
      data-testid="person-request-outside"
    >
      <Hourglass
        aria-hidden
        className="text-muted-foreground mt-0.5 size-4 shrink-0"
      />
      <p className="text-muted-foreground min-w-0 wrap-break-word">
        {t('conversation.personRequest.outside')}
      </p>
    </div>
  );
}

function ChatRequestCard({
  chat,
  view,
  status,
}: {
  chat: ChatRequest;
  view: ChatRequestView;
  status: PersonRequestStatus;
}) {
  const { t, i18n } = useTranslation();
  const fields = view.fields ?? [];
  const form = useAnswerForm(fields);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [refusal, setRefusal] = useState<RequestRefusal | null>(null);
  // Answered from this card: the record reads "You answered", even with no
  // token to read the reader's id from.
  const [answeredHere, setAnsweredHere] = useState(false);
  const [confirmCancel, setConfirmCancel] = useState<ActiveState>('INACTIVE');

  if (status !== 'open') {
    const byYou =
      status === 'answered' &&
      (answeredHere ||
        (Boolean(chat.readerId) &&
          view.answered_by?.user_id === chat.readerId));
    return (
      <RequestRecord
        view={view}
        status={status}
        byYou={byYou}
        // Someone else's answer landed first: say so under who it was.
        note={
          refusal?.code === 'already_answered'
            ? t('personRequests.errors.already_answered')
            : null
        }
        language={i18n.language}
      />
    );
  }

  const detail = chat.detail;
  // The detail, once read, is the authority on who may do what.
  const asked = detail ? detail.you.asked : Boolean(view.you_are_asked);
  const canAnswer =
    chat.load === 'missing'
      ? false
      : detail
        ? detail.you.can_answer
        : Boolean(view.you_are_asked);
  const canCancel = Boolean(detail?.you.can_cancel);
  const refusalText =
    refusal &&
    !SAID_BY_STATE.has(refusal.code) &&
    refusal.code !== 'comment_too_long'
      ? t(`personRequests.errors.${refusal.code}`)
      : null;
  const deadline = view.deadline
    ? formatDeadline(view.deadline, intlLocale(i18n.language))
    : '';

  const send = async (handle: string) => {
    setRefusal(null);
    if (!form.check(t)) {
      setDetailsOpen(true);
      return;
    }
    const result = await chat.answer(handle, form.comment, form.values);
    if (!result) {
      setAnsweredHere(true);
      return;
    }
    setRefusal(result);
    if (result.code === 'bad_field_values') {
      form.markRefused(t, result.fieldErrors);
      setDetailsOpen(true);
    }
    if (result.code === 'comment_too_long') setDetailsOpen(true);
  };

  const cancel = async () => {
    setRefusal(null);
    const result = await chat.cancel();
    // Closed meanwhile (answered, expired): the record says what happened.
    if (result && !SAID_BY_STATE.has(result.code)) throw result;
  };

  const refusalAlert = refusalText && (
    <Alert variant="destructive">
      <AlertDescription>{refusalText}</AlertDescription>
    </Alert>
  );

  if (asked) {
    const answers = view.answers ?? [];
    const others = (view.asked ?? []).filter(
      (person) => chat.readerId && person.user_id !== chat.readerId,
    );
    const names = new Intl.ListFormat(intlLocale(i18n.language), {
      type: 'conjunction',
    }).format(others.map((person) => person.label));
    const meta = others.length
      ? [
          t('conversation.personRequest.alsoAsked', { ...NO_ESCAPE, names }),
          deadline &&
            t('personRequests.answerBy', { ...NO_ESCAPE, time: deadline }),
        ]
      : [
          deadline &&
            t('personRequests.answerByLong', { ...NO_ESCAPE, time: deadline }),
        ];
    return (
      <ToolCallCard
        data-testid="person-request-card"
        leading={<RequestTile />}
        title={view.title}
        state={
          <Badge variant="warning">
            {t('conversation.personRequest.needsYourAnswer')}
          </Badge>
        }
        actions={
          canAnswer &&
          answers.length > 0 && (
            <>
              {answers.map((option, index) => (
                <Button
                  key={option.sourceHandle}
                  type="button"
                  // The first answer is the primary one (answers are free labels).
                  variant={index === 0 ? 'default' : 'outline'}
                  size="xs"
                  shape="pill"
                  className="max-w-full min-w-0"
                  loading={chat.pending === option.sourceHandle}
                  disabled={
                    chat.pending !== null &&
                    chat.pending !== option.sourceHandle
                  }
                  onClick={() => void send(option.sourceHandle)}
                >
                  <span className="truncate">{option.label}</span>
                </Button>
              ))}
              <IconButton
                label={t('conversation.toolApproval.details')}
                variant="ghost-muted"
                size="icon-xs"
                shape="pill"
                aria-expanded={detailsOpen}
                onClick={() => setDetailsOpen(!detailsOpen)}
              >
                <ChevronDown
                  aria-hidden
                  className={cn(
                    'transition-transform duration-200',
                    detailsOpen && 'rotate-180',
                  )}
                />
              </IconButton>
            </>
          )
        }
      >
        <div className="flex flex-col gap-3">
          {view.message && (
            <p className="whitespace-pre-wrap">{view.message}</p>
          )}
          {canAnswer && detailsOpen && (
            <div className="pt-2">
              <RequestFields
                form={form}
                fields={fields}
                labelSurface="muted"
                commentError={
                  refusal?.code === 'comment_too_long'
                    ? t('personRequests.errors.comment_too_long')
                    : undefined
                }
              />
            </div>
          )}
          {refusalAlert}
          {!canAnswer && !refusal && (
            <p className="text-muted-foreground">
              {t('personRequests.cannotAnswer')}
            </p>
          )}
          {meta.some(Boolean) && (
            <p className="text-muted-foreground text-xs">
              {meta.filter(Boolean).join(' · ')}
            </p>
          )}
        </div>
      </ToolCallCard>
    );
  }

  const line = [
    waitingText(t, view),
    view.created_at &&
      t('conversation.personRequest.askedAt', {
        ...NO_ESCAPE,
        time: whenText(view.created_at, i18n.language),
      }),
    deadline && t('personRequests.answerBy', { ...NO_ESCAPE, time: deadline }),
  ].filter(Boolean);
  return (
    <>
      <ToolCallCard
        data-testid="person-request-waiting"
        surface="subtle"
        leading={<RequestTile tone="muted" />}
        title={view.title}
        actions={
          canCancel && (
            <Button
              type="button"
              variant="link"
              size="inline"
              loading={chat.pending === 'cancel'}
              onClick={() => setConfirmCancel('ACTIVE')}
            >
              {t('personRequests.cancel')}
            </Button>
          )
        }
      >
        <div className="flex flex-col gap-3">
          <p className="text-muted-foreground">{line.join(' · ')}</p>
          {refusalAlert}
        </div>
      </ToolCallCard>
      <ConfirmationModal
        message={t('conversation.personRequest.cancelConfirm', {
          ...NO_ESCAPE,
          title: view.title,
        })}
        description={t('conversation.personRequest.cancelConsequence')}
        modalState={confirmCancel}
        setModalState={setConfirmCancel}
        submitLabel={t('personRequests.cancel')}
        cancelLabel={t('conversation.personRequest.keepWaiting')}
        variant="destructive"
        handleSubmit={cancel}
        error={(reason) =>
          t(
            `personRequests.errors.${(reason as RequestRefusal | undefined)?.code ?? 'internal_error'}`,
          )
        }
      />
    </>
  );
}

/** A settled request: what happened, the comment, and why the run stopped there if it did. */
function RequestRecord({
  view,
  status,
  byYou,
  note,
  language,
}: {
  view: ChatRequestView;
  status: PersonRequestStatus;
  byYou: boolean;
  note: string | null;
  language: string;
}) {
  const { t } = useTranslation();
  const reason =
    view.run_ended?.failed_reason ??
    (status === 'cancelled' ? 'request_cancelled' : null);
  // The request's own end (expired, cancelled) is said above; any other is
  // a failure after the answer, said in full.
  const stopped = reason !== null && reason.startsWith('request_');
  const failure =
    reason === null || stopped
      ? null
      : FAILED_ENDS.has(reason)
        ? reason
        : 'resume_failed';
  return (
    <div
      className="my-2 mr-5 ml-6 flex min-w-0 items-start gap-2 text-sm"
      data-testid="person-request-record"
    >
      <UserCheck
        aria-hidden
        className="text-muted-foreground mt-0.5 size-4 shrink-0"
      />
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <p className="min-w-0 wrap-break-word">
          <span className="text-foreground">{view.title}</span>{' '}
          <span className="text-muted-foreground">
            · {settledText(t, view, status, byYou, language)}
          </span>
        </p>
        {view.comment && (
          <p className="text-muted-foreground text-xs wrap-break-word">
            {t('personRequests.quoted', { ...NO_ESCAPE, text: view.comment })}
          </p>
        )}
        {note && <p className="text-muted-foreground text-xs">{note}</p>}
        {stopped && (
          <p className="text-muted-foreground text-xs">
            {t('conversation.personRequest.runEnded.stopped')}
          </p>
        )}
        {failure && (
          <Alert variant="destructive" role="status" className="mt-1.5">
            <AlertDescription>
              {t(`conversation.personRequest.runEnded.${failure}`)}
            </AlertDescription>
          </Alert>
        )}
      </div>
    </div>
  );
}
