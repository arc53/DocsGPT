import { Clock, UserCheck, Users } from 'lucide-react';
import { useState, type ReactNode } from 'react';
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
import { FormField } from '@/components/ui/form-field';
import { Input } from '@/components/ui/input';
import { LoadingState } from '@/components/ui/loading-state';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  PanelBody,
  PanelFooter,
  PanelHeader,
  SidePanel,
} from '@/components/ui/side-panel';
import { Textarea } from '@/components/ui/textarea';

import { selectToken } from '../preferences/preferenceSlice';
import {
  formatClock,
  formatDeadline,
  intlLocale,
} from '../utils/dateTimeUtils';
import { readerIdFromToken } from '../utils/personLabel';
import { NO_ESCAPE, requestStarterLine } from './format';
import type { PersonRequest, RequestField } from './types';
import { usePersonRequest, type RequestRefusal } from './usePersonRequest';

/** Longest text a field keeps, and a long text field (`person_requests/state.py`). */
const TEXT_MAX_CHARS = 1000;
const LONG_TEXT_MAX_CHARS = 10000;
/** Longest comment kept with an answer. */
const COMMENT_MAX_CHARS = 4000;

/** Refusals the panel's state already says (it moved to who answered, or why it closed). */
const SAID_BY_STATE: ReadonlySet<string> = new Set([
  'already_answered',
  'expired',
  'cancelled',
]);

/** The request's warning tile, as Needs you draws its row. */
function RequestTile() {
  return (
    <span className="bg-warning/10 text-warning grid size-8 shrink-0 place-items-center rounded-md">
      <UserCheck aria-hidden className="size-4" />
    </span>
  );
}

/** "14:02" today, else the date and time: when something happened. */
const whenText = (iso: string | null | undefined, language: string) => {
  if (!iso) return '';
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '';
  return at.toDateString() === new Date().toDateString()
    ? formatClock(at)
    : formatDeadline(iso, intlLocale(language));
};

const fieldDefault = (field: RequestField) =>
  field.default === null || field.default === undefined
    ? ''
    : String(field.default);

const valueText = (value: unknown): string =>
  value === null || value === undefined || value === ''
    ? '—'
    : typeof value === 'object'
      ? JSON.stringify(value)
      : String(value);

/** The fields a refused `bad_field_values` names: each server message starts with the field's label. */
const fieldsNamedIn = (fields: RequestField[], messages: string[]) =>
  fields
    .filter((field) =>
      messages.some((message) => message.startsWith(`${field.label} `)),
    )
    .map((field) => field.key);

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
 * asked and until when, and may cancel it. It follows the request's events,
 * so an answer from someone else lands while it is open.
 */
export default function RequestPanel({
  requestId,
  onClose,
  onSettled,
}: RequestPanelProps) {
  if (!requestId) return null;
  return (
    <SidePanel
      open
      onOpenChange={(open) => !open && onClose()}
      aria-describedby={undefined}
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
  const { request, load, pending, reload, answer, cancel } =
    usePersonRequest(requestId);
  const [values, setValues] = useState<Record<string, string> | null>(null);
  const [comment, setComment] = useState('');
  const [invalid, setInvalid] = useState<Record<string, string>>({});
  const [refusal, setRefusal] = useState<RequestRefusal | null>(null);
  // Answered in this panel: the success state, even with no token to read
  // the reader's id from.
  const [answeredHere, setAnsweredHere] = useState(false);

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
  const current =
    values ??
    Object.fromEntries(fields.map((field) => [field.key, fieldDefault(field)]));
  const readerId = readerIdFromToken(token);
  const pastDeadline =
    request.status === 'open' && Date.parse(request.deadline) <= Date.now();
  const status = pastDeadline ? 'expired' : request.status;
  const byYou =
    status === 'answered' &&
    (answeredHere ||
      (Boolean(readerId) && request.answered_by?.user_id === readerId));
  const canAnswer = status === 'open' && request.you.can_answer;
  const canCancel = status === 'open' && request.you.can_cancel;
  const others = request.asked.filter(
    (person) => !(readerId && person.user_id === readerId),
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
        whenText(request.created_at, i18n.language),
      ]
        .filter(Boolean)
        .join(' · ')}
    />
  );

  const send = async (handle: string) => {
    setRefusal(null);
    const problems: Record<string, string> = {};
    for (const field of fields) {
      const value = (current[field.key] ?? '').trim();
      if (field.type === 'number' && value && Number.isNaN(Number(value)))
        problems[field.key] = t('personRequests.numberInvalid');
    }
    setInvalid(problems);
    if (Object.keys(problems).length) return;
    const result = await answer(handle, comment, current);
    if (!result) {
      setAnsweredHere(true);
      onSettled?.(null);
      return;
    }
    setRefusal(result);
    if (result.code === 'bad_field_values') {
      setInvalid(
        Object.fromEntries(
          fieldsNamedIn(fields, result.fieldErrors).map((key) => [
            key,
            t('personRequests.fieldInvalid'),
          ]),
        ),
      );
    }
    if (SAID_BY_STATE.has(result.code) || result.code === 'not_allowed')
      onSettled?.(null);
  };

  const sendCancel = async () => {
    setRefusal(null);
    const result = await cancel();
    if (result) setRefusal(result);
    if (!result || SAID_BY_STATE.has(result.code)) onSettled?.(null);
  };

  /** What happened to it, as the Alert at the top says. */
  const outcome = (): ReactNode => {
    if (status === 'answered') {
      const values = {
        ...NO_ESCAPE,
        answer: request.answer?.label ?? request.answer?.id ?? '',
        time: whenText(request.answered_at ?? request.closed_at, i18n.language),
      };
      const quote = request.comment
        ? t('personRequests.quoted', { ...NO_ESCAPE, text: request.comment })
        : null;
      if (byYou) {
        return (
          <Alert variant="success">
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
              time: whenText(
                request.closed_at ?? request.deadline,
                i18n.language,
              ),
            })}
          </AlertDescription>
        </Alert>
      );
    }
    if (status === 'cancelled') {
      return (
        <Alert variant="info" role="status">
          <AlertDescription>
            {t('personRequests.cancelled', {
              ...NO_ESCAPE,
              time: whenText(request.closed_at, i18n.language),
            })}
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
  const detailItems = (['tool', 'action', 'arguments'] as const).filter(
    (key) =>
      details[key] !== undefined &&
      details[key] !== null &&
      details[key] !== '' &&
      !(
        typeof details[key] === 'object' &&
        Object.keys(details[key] as object).length === 0
      ),
  );
  const answeredValues =
    status === 'answered' && request.field_values
      ? fields.filter((field) => field.key in (request.field_values ?? {}))
      : [];

  const refusalText =
    refusal && !(SAID_BY_STATE.has(refusal.code) && request.status !== 'open')
      ? t(`personRequests.errors.${refusal.code}`)
      : null;

  const answers = request.answers ?? [];
  // The first answer is the primary one, placed last, as Save is.
  const ordered = [...answers.slice(1).reverse(), ...answers.slice(0, 1)];

  return (
    <>
      {header}
      <PanelBody>
        {outcome()}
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
                  mono={key === 'arguments'}
                >
                  {valueText(details[key])}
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
          <div className="flex flex-col gap-5">
            {fields.map((field) => (
              <FormField
                key={field.key}
                labelSurface="background"
                label={field.label}
                error={invalid[field.key]}
              >
                {field.type === 'choice' ? (
                  <Select
                    value={current[field.key] || undefined}
                    onValueChange={(value) =>
                      setValues({ ...current, [field.key]: value })
                    }
                  >
                    <SelectTrigger size="field" className="w-full">
                      <SelectValue placeholder={t('personRequests.choose')} />
                    </SelectTrigger>
                    <SelectContent>
                      {(field.options ?? []).map((option) => (
                        <SelectItem key={option} value={option}>
                          {option}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : field.type === 'long_text' ? (
                  <Textarea
                    rows={3}
                    maxLength={LONG_TEXT_MAX_CHARS}
                    value={current[field.key] ?? ''}
                    onChange={(e) =>
                      setValues({ ...current, [field.key]: e.target.value })
                    }
                  />
                ) : (
                  <Input
                    type="text"
                    inputMode={field.type === 'number' ? 'decimal' : undefined}
                    maxLength={TEXT_MAX_CHARS}
                    value={current[field.key] ?? ''}
                    onChange={(e) =>
                      setValues({ ...current, [field.key]: e.target.value })
                    }
                  />
                )}
              </FormField>
            ))}
            <FormField
              labelSurface="background"
              label={t('personRequests.comment')}
              hint={
                request.starter && !request.you.is_starter
                  ? t('personRequests.commentHint', {
                      ...NO_ESCAPE,
                      name: request.starter.label,
                    })
                  : undefined
              }
              error={
                refusal?.code === 'comment_too_long'
                  ? t('personRequests.errors.comment_too_long')
                  : undefined
              }
            >
              <Textarea
                rows={2}
                maxLength={COMMENT_MAX_CHARS}
                value={comment}
                onChange={(e) => setComment(e.target.value)}
              />
            </FormField>
          </div>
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
                    time: formatDeadline(
                      request.deadline,
                      intlLocale(i18n.language),
                    ),
                  },
                )}
              </span>
            </p>
          </div>
        )}
      </PanelBody>
      {canAnswer && answers.length > 0 && (
        <PanelFooter className="flex-wrap">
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
      {!canAnswer && canCancel && (
        <PanelFooter>
          <Button
            type="button"
            variant="outline"
            size="lg"
            shape="pill"
            loading={pending === 'cancel'}
            onClick={() => void sendCancel()}
          >
            {t('personRequests.cancel')}
          </Button>
        </PanelFooter>
      )}
    </>
  );
}
