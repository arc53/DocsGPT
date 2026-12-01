import { Clock, Users } from 'lucide-react';
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import {
  DescriptionItem,
  DescriptionList,
} from '@/components/ui/description-list';
import { EmptyState } from '@/components/ui/empty-state';
import { LoadingState } from '@/components/ui/loading-state';
import {
  PanelBody,
  PanelFooter,
  PanelHeader,
  SidePanel,
} from '@/components/ui/side-panel';

import { useDeadlineClock } from '../hooks/useDeadlineClock';
import type { ActiveState } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import { intlLocale } from '../utils/dateTimeUtils';
import { readerIdFromToken } from '../utils/personLabel';
import { RequestFields, useAnswerForm } from './answerForm';
import CancelRequestConfirm from './CancelRequestConfirm';
import {
  answeredByReader,
  NO_ESCAPE,
  requestStarterLine,
  SAID_BY_STATE,
  requestTime,
} from './format';
import RefreshFailedAlert from './RefreshFailedAlert';
import RequestTile from './RequestTile';
import type { PersonRequest } from './types';
import { usePersonRequest, type RequestRefusal } from './usePersonRequest';

const valueText = (value: unknown): string =>
  value === null || value === undefined || value === ''
    ? '—'
    : typeof value === 'object'
      ? JSON.stringify(value)
      : String(value);

export type RequestPanelProps = {
  /** The request to show; null shows nothing. */
  requestId: string | null;
  onClose: () => void;
  /**
   * After an answer or a cancel, or a refusal that moved the request on
   * (someone answered first): lists showing it can refetch.
   */
  onSettled?: (request: PersonRequest | null) => void;
};

/**
 * The panel a person answers a request in (H4): a modal side panel with the
 * message, the details a tool request carries, the fields to fill in, a
 * comment and one button per answer (the first answer is the primary one).
 * Answered, expired and cancelled requests show what happened and no
 * buttons; the person who started the run, when not asked, sees who is
 * asked and until when. The starter may cancel an open request: a Cancel
 * button when there is nothing to answer, a quiet link at the footer's start
 * beside the answers when also asked. It follows the request's events,
 * so an answer from someone else lands while it is open.
 */
export default function RequestPanel({
  requestId,
  onClose,
  onSettled,
}: RequestPanelProps) {
  // Opened from a row that has gone since (the waiting card's, or a request
  // answered here and dropped from Now): focus goes to the request's row
  // when the page lists it, else to the page's own link in the navigation.
  const focusFallback = useCallback(() => {
    const row = `[data-request-id="${CSS.escape(requestId ?? '')}"]`;
    return (
      document.querySelector<HTMLElement>(`${row}[tabindex], ${row} button`) ??
      document.querySelector<HTMLElement>('a[aria-current="page"]')
    );
  }, [requestId]);
  if (!requestId) return null;
  return (
    <SidePanel
      open
      onOpenChange={(open) => !open && onClose()}
      aria-describedby={undefined}
      focusFallback={focusFallback}
    >
      <RequestPanelContent
        key={requestId}
        requestId={requestId}
        onSettled={onSettled}
      />
    </SidePanel>
  );
}

function RequestPanelContent({
  requestId,
  onSettled,
}: {
  requestId: string;
  onSettled?: (request: PersonRequest | null) => void;
}) {
  const { t, i18n } = useTranslation();
  const token = useSelector(selectToken);
  const { request, load, refreshFailed, pending, reload, answer, cancel } =
    usePersonRequest(requestId);
  const form = useAnswerForm(request?.fields ?? []);
  const [refusal, setRefusal] = useState<RequestRefusal | null>(null);
  // Answered in this panel: the success state, even with no token to read
  // the reader's id from.
  const [answeredHere, setAnsweredHere] = useState(false);
  // Answered or cancelled here: the button that had focus has gone, so the
  // outcome takes it once the confirmation (if any) has closed.
  const [settledHere, setSettledHere] = useState(false);
  const outcomeRef = useRef<HTMLDivElement>(null);
  const [confirmCancel, setConfirmCancel] = useState<ActiveState>('INACTIVE');
  // Read again when the deadline passes: the buttons give way to "Nobody
  // answered in time" without a click.
  const now = useDeadlineClock([request?.deadline]);
  const settledStatus = request?.status;
  useEffect(() => {
    if (settledHere && confirmCancel === 'INACTIVE')
      outcomeRef.current?.focus();
  }, [settledHere, confirmCancel, settledStatus]);

  if (!request) {
    return (
      <>
        <PanelHeader
          title={t('personRequests.request')}
          leading={<RequestTile />}
        />
        <PanelBody>
          {load === 'loading' ? (
            <LoadingState fill="block" />
          ) : load === 'missing' ? (
            <EmptyState
              illustration="none"
              size="sm"
              title={t('personRequests.notFound')}
            />
          ) : (
            <EmptyState
              tone="destructive"
              illustration="none"
              size="sm"
              title={t('personRequests.loadError')}
              onRetry={() => void reload()}
            />
          )}
        </PanelBody>
      </>
    );
  }

  const fields = request.fields ?? [];
  const readerId = readerIdFromToken(token);
  const pastDeadline =
    request.status === 'open' && Date.parse(request.deadline) <= now;
  const status = pastDeadline ? 'expired' : request.status;
  const byYou =
    status === 'answered' &&
    answeredByReader(request.answered_by, readerId, answeredHere);
  const canAnswer = status === 'open' && request.you.can_answer;
  const canCancel = status === 'open' && request.you.can_cancel;
  // With no reader id (auth off) nobody can be told apart from the reader.
  const others = request.asked.filter(
    (person) => Boolean(readerId) && person.user_id !== readerId,
  );
  const listNames = (names: string[]) =>
    new Intl.ListFormat(intlLocale(i18n.language), {
      type: 'conjunction',
    }).format(names);

  const header = (
    <PanelHeader
      title={request.title}
      leading={<RequestTile />}
      description={[
        request.source?.name,
        requestStarterLine(t, request.trigger, request.starter),
        requestTime(request.created_at, i18n.language),
      ]
        .filter(Boolean)
        .join(' · ')}
    />
  );

  const send = async (handle: string) => {
    setRefusal(null);
    if (!form.check(t)) return;
    const result = await answer(handle, form.comment, form.values);
    if (!result) {
      setAnsweredHere(true);
      setSettledHere(true);
      onSettled?.(null);
      return;
    }
    setRefusal(result);
    if (result.code === 'bad_field_values')
      form.markRefused(t, result.fieldErrors);
    if (SAID_BY_STATE.has(result.code) || result.code === 'not_allowed')
      onSettled?.(null);
  };

  // Asked first, as in the chat; a refusal stays in the confirmation.
  const sendCancel = async () => {
    setRefusal(null);
    const result = await cancel();
    if (!result || SAID_BY_STATE.has(result.code)) {
      setSettledHere(true);
      onSettled?.(null);
    }
    return result;
  };

  /** What happened to it, as the Alert at the top says. */
  const outcome = (): ReactNode => {
    if (status === 'answered') {
      const values = {
        ...NO_ESCAPE,
        answer: request.answer?.label ?? request.answer?.id ?? '',
        time: requestTime(
          request.answered_at ?? request.closed_at,
          i18n.language,
        ),
      };
      const quote = request.comment
        ? t('personRequests.quoted', { ...NO_ESCAPE, text: request.comment })
        : null;
      if (byYou) {
        return (
          <Alert variant="success" role="status">
            <AlertTitle>{t('personRequests.answeredByYou', values)}</AlertTitle>
            {quote && (
              <AlertDescription>
                <p className="wrap-break-word">{quote}</p>
              </AlertDescription>
            )}
          </Alert>
        );
      }
      return (
        <Alert variant="info" role="status">
          <AlertTitle className="wrap-break-word">
            {t('personRequests.answeredBy', {
              ...values,
              name: request.answered_by?.label ?? '',
            })}
          </AlertTitle>
          <AlertDescription>
            {quote && <p className="wrap-break-word">{quote}</p>}
            {request.you.asked && <p>{t('personRequests.nothingLeft')}</p>}
          </AlertDescription>
        </Alert>
      );
    }
    if (status === 'expired') {
      return (
        <Alert variant="info" role="status">
          <AlertDescription>
            {t('personRequests.expired', {
              ...NO_ESCAPE,
              time: requestTime(
                request.closed_at ?? request.deadline,
                i18n.language,
              ),
            })}
          </AlertDescription>
        </Alert>
      );
    }
    if (status === 'cancelled') {
      const time = requestTime(request.closed_at, i18n.language);
      return (
        <Alert variant="info" role="status">
          <AlertDescription>
            {time
              ? t('personRequests.cancelled', { ...NO_ESCAPE, time })
              : t('personRequests.cancelledNoTime')}
          </AlertDescription>
        </Alert>
      );
    }
    // A refused answer says it already (`not_allowed`).
    if (request.you.asked && !canAnswer && !refusal) {
      return (
        <Alert variant="info" role="status">
          <AlertDescription>
            {t('personRequests.cannotAnswer')}
          </AlertDescription>
        </Alert>
      );
    }
    return null;
  };

  const details = request.details ?? {};
  // Arguments that could not be checked for secrets are left out, and said so.
  const withheld = details.arguments_withheld === true;
  const detailItems = (['tool', 'action', 'arguments'] as const).filter(
    (key) =>
      (key === 'arguments' && withheld) ||
      (details[key] !== undefined &&
        details[key] !== null &&
        details[key] !== '' &&
        !(
          typeof details[key] === 'object' &&
          Object.keys(details[key] as object).length === 0
        )),
  );
  const answeredValues =
    status === 'answered' && request.field_values
      ? fields.filter((field) => field.key in (request.field_values ?? {}))
      : [];

  // A comment too long is said under the comment.
  const refusalText =
    refusal &&
    !(SAID_BY_STATE.has(refusal.code) && request.status !== 'open') &&
    refusal.code !== 'comment_too_long'
      ? t(`personRequests.errors.${refusal.code}`)
      : null;

  const shownOutcome = outcome();
  const answers = request.answers ?? [];
  // The first answer is the primary one, placed last, as Save is.
  const ordered = [...answers.slice(1).reverse(), ...answers.slice(0, 1)];
  const showAnswers = canAnswer && answers.length > 0;

  return (
    <>
      {header}
      <PanelBody>
        {refreshFailed && <RefreshFailedAlert onRetry={reload} />}
        {shownOutcome && (
          <div ref={outcomeRef} tabIndex={-1} className="outline-none">
            {shownOutcome}
          </div>
        )}
        {refusalText && (
          <Alert variant="destructive">
            <AlertDescription>{refusalText}</AlertDescription>
          </Alert>
        )}
        {request.message && (
          <p className="text-foreground text-sm leading-6 wrap-break-word whitespace-pre-wrap">
            {request.message}
          </p>
        )}
        {detailItems.length > 0 && (
          <Card variant="subtle">
            <DescriptionList size="sm">
              {detailItems.map((key) => (
                <DescriptionItem
                  key={key}
                  label={t(`personRequests.details.${key}`)}
                  mono={key === 'arguments' && !withheld}
                >
                  {key === 'arguments' && withheld
                    ? t('personRequests.details.argumentsWithheld')
                    : valueText(details[key])}
                </DescriptionItem>
              ))}
            </DescriptionList>
          </Card>
        )}
        {answeredValues.length > 0 && (
          <DescriptionList size="sm">
            {answeredValues.map((field) => (
              <DescriptionItem key={field.key} label={field.label}>
                {valueText(request.field_values?.[field.key])}
              </DescriptionItem>
            ))}
          </DescriptionList>
        )}
        {canAnswer && (
          <RequestFields
            form={form}
            fields={fields}
            labelSurface="background"
            commentHint={
              request.starter && !request.you.is_starter
                ? t('personRequests.commentHint', {
                    ...NO_ESCAPE,
                    name: request.starter.label,
                  })
                : undefined
            }
            commentError={
              refusal?.code === 'comment_too_long'
                ? t('personRequests.errors.comment_too_long')
                : undefined
            }
          />
        )}
        {status === 'open' && (
          <div className="text-muted-foreground flex flex-col gap-1.5 text-xs">
            {(canAnswer ? others.length > 0 : request.asked.length > 0) && (
              <p className="flex items-start gap-2">
                <Users aria-hidden className="mt-0.5 size-3.5 shrink-0" />
                <span className="min-w-0 wrap-break-word">
                  {t(
                    canAnswer
                      ? 'personRequests.alsoAsked'
                      : 'personRequests.asked',
                    {
                      ...NO_ESCAPE,
                      names: listNames(
                        (canAnswer ? others : request.asked).map(
                          (person) => person.label,
                        ),
                      ),
                    },
                  )}
                </span>
              </p>
            )}
            <p className="flex items-start gap-2">
              <Clock aria-hidden className="mt-0.5 size-3.5 shrink-0" />
              <span className="min-w-0">
                {t(
                  canAnswer
                    ? 'personRequests.answerByLong'
                    : 'personRequests.waitingUntil',
                  {
                    ...NO_ESCAPE,
                    time: requestTime(
                      request.deadline,
                      i18n.language,
                      'deadline',
                    ),
                  },
                )}
              </span>
            </p>
          </div>
        )}
      </PanelBody>
      {showAnswers && (
        <PanelFooter className="flex-wrap">
          {canCancel && (
            // The starter who is also asked: a quiet link at the footer's
            // start, apart from the answers (free labels, as pills).
            <Button
              type="button"
              variant="link"
              size="inline"
              className="mr-auto self-center"
              loading={pending === 'cancel'}
              disabled={pending !== null && pending !== 'cancel'}
              onClick={() => setConfirmCancel('ACTIVE')}
            >
              {t('personRequests.cancel')}
            </Button>
          )}
          {ordered.map((option) => {
            const primary = option === answers[0];
            return (
              <Button
                key={option.sourceHandle}
                type="button"
                variant={primary ? 'default' : 'outline'}
                size="lg"
                shape="pill"
                className="max-w-full min-w-0"
                disabled={pending !== null && pending !== option.sourceHandle}
                loading={pending === option.sourceHandle}
                onClick={() => void send(option.sourceHandle)}
              >
                <span className="truncate">{option.label}</span>
              </Button>
            );
          })}
        </PanelFooter>
      )}
      {!showAnswers && canCancel && (
        <PanelFooter>
          <Button
            type="button"
            variant="outline"
            size="lg"
            shape="pill"
            loading={pending === 'cancel'}
            onClick={() => setConfirmCancel('ACTIVE')}
          >
            {t('personRequests.cancel')}
          </Button>
        </PanelFooter>
      )}
      <CancelRequestConfirm
        title={request.title}
        modalState={confirmCancel}
        setModalState={setConfirmCancel}
        onConfirm={sendCancel}
      />
    </>
  );
}
