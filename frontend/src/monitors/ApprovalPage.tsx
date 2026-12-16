import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';

import monitorsService, {
  type DecisionResult,
} from '@/api/services/monitorsService';
import DocsGPTMark from '@/assets/logo-b.svg';
import DocsGPTMarkWhite from '@/assets/logo-w.svg';
import { Head } from '@/components/Head';
import { Alert } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { EmptyState } from '@/components/ui/empty-state';
import { FormField } from '@/components/ui/form-field';
import { LoadingState } from '@/components/ui/loading-state';
import { SectionHeader } from '@/components/ui/section-header';
import { Textarea } from '@/components/ui/textarea';
import { useDarkTheme } from '@/hooks';
import { formatDeadline } from '@/utils/dateTimeUtils';

import type { ApprovalView } from './types';

type Load =
  | { state: 'loading' }
  | { state: 'missing' }
  | { state: 'error' }
  | { state: 'ok'; view: ApprovalView };

/** The default buttons are translated; options the agent wrote are shown as written. */
const DEFAULT_OPTIONS = new Set(['approve', 'reject']);

/**
 * The public page behind an approval link (`/approve/<token>`). Opening it
 * only reads the question: nothing is decided until a button is pressed,
 * which POSTs the decision (and the optional comment) once.
 */
export default function ApprovalPage() {
  const { t } = useTranslation();
  const { token = '' } = useParams<{ token: string }>();
  const [isDarkTheme] = useDarkTheme();
  const [load, setLoad] = useState<Load>({ state: 'loading' });
  const [comment, setComment] = useState('');
  const [pending, setPending] = useState<string | null>(null);
  const [outcome, setOutcome] = useState<DecisionResult | null>(null);
  // The comment this visitor sent, echoed back with the confirmation.
  const [sentComment, setSentComment] = useState('');

  const fetchView = useCallback(async () => {
    setLoad({ state: 'loading' });
    const result = await monitorsService.getApproval(token);
    setLoad(result.state === 'ok' ? result : { state: result.state });
  }, [token]);

  useEffect(() => {
    void fetchView();
  }, [fetchView]);

  const label = (option: string) =>
    DEFAULT_OPTIONS.has(option.toLowerCase())
      ? t(`approval.options.${option.toLowerCase()}`)
      : option;

  const decide = async (option: string) => {
    setPending(option);
    const result = await monitorsService.decideApproval(token, option, comment);
    setPending(null);
    setOutcome(result);
    if (result.state === 'decided') setSentComment(comment.trim());
  };

  // Anyone with the link can open this page, and an agent wrote its text.
  const noIndex = <Head robots="noindex, nofollow" />;

  const shell = (children: React.ReactNode) => (
    <main className="bg-background flex min-h-dvh flex-col items-center px-4 py-10">
      {noIndex}
      <div className="flex w-full max-w-xl flex-col gap-6">
        <img
          src={isDarkTheme ? DocsGPTMarkWhite : DocsGPTMark}
          alt={t('approval.logoAlt')}
          className="h-10 w-auto self-start"
        />
        {children}
      </div>
    </main>
  );

  if (load.state === 'loading') {
    return (
      <>
        {noIndex}
        <LoadingState fill="screen" />
      </>
    );
  }
  if (load.state === 'missing') {
    return shell(
      <EmptyState
        size="sm"
        illustration="none"
        title={t('approval.missingTitle')}
        description={t('approval.missingDescription')}
      />,
    );
  }
  if (load.state === 'error') {
    return shell(
      <EmptyState
        size="sm"
        illustration="none"
        tone="destructive"
        title={t('approval.loadError')}
        onRetry={() => void fetchView()}
      />,
    );
  }

  const { view } = load;
  const decided =
    outcome?.state === 'decided'
      ? outcome.decision
      : outcome?.state === 'already'
        ? (outcome.decision ?? view.decision)
        : view.decided
          ? view.decision
          : null;
  const open = !decided && view.waiting && outcome?.state !== 'missing';

  return shell(
    <Card variant="outline" padding="lg" className="gap-5">
      <SectionHeader
        as="h2"
        size="title"
        title={view.question || t('approval.untitled')}
      />
      {view.details && (
        <p
          className="text-foreground text-sm wrap-break-word whitespace-pre-wrap"
          data-testid="approval-details"
        >
          {view.details}
        </p>
      )}
      {decided && outcome?.state === 'decided' ? (
        <Alert variant="success" role="status">
          <p>
            {t('approval.thanks', {
              decision: label(decided),
              interpolation: { escapeValue: false },
            })}
          </p>
          {sentComment && (
            <p
              className="wrap-break-word whitespace-pre-wrap"
              data-testid="approval-sent-comment"
            >
              {t('approval.yourComment', {
                comment: sentComment,
                interpolation: { escapeValue: false },
              })}
            </p>
          )}
        </Alert>
      ) : decided ? (
        // Someone decided before this visit: a fact, not this visitor's success.
        <Alert variant="info" role="status">
          {t('approval.alreadyDecided', {
            decision: label(decided),
            interpolation: { escapeValue: false },
          })}
        </Alert>
      ) : !open ? (
        <Alert variant="info" role="status">
          {t('approval.notWaiting')}
        </Alert>
      ) : (
        <div className="flex flex-col gap-5">
          {view.allow_comment && (
            <FormField label={t('approval.commentLabel')}>
              <Textarea
                value={comment}
                maxLength={2000}
                onChange={(event) => setComment(event.target.value)}
                placeholder={t('approval.commentPlaceholder')}
              />
            </FormField>
          )}
          {outcome?.state === 'limited' && (
            <Alert variant="warning">{t('approval.rateLimited')}</Alert>
          )}
          {(outcome?.state === 'error' || outcome?.state === 'invalid') && (
            <Alert variant="destructive">{t('approval.submitError')}</Alert>
          )}
          <div
            className={
              view.options.length > 2
                ? 'flex flex-col gap-2'
                : 'flex flex-col gap-2 sm:flex-row sm:flex-wrap'
            }
          >
            {view.options.map((option) => (
              <Button
                place="row"
                className="h-auto min-h-8 max-w-full"
                key={option}
                type="button"
                variant="outline"
                loading={pending === option}
                disabled={pending !== null}
                onClick={() => void decide(option)}
              >
                <span className="py-1 wrap-anywhere whitespace-normal">
                  {label(option)}
                </span>
              </Button>
            ))}
          </div>
          <p className="text-muted-foreground text-xs">
            {t('approval.onceOnly')}
            {view.expires_at && (
              <>
                {' '}
                {t('approval.expiresAt', {
                  date: formatDeadline(view.expires_at),
                  interpolation: { escapeValue: false },
                })}
              </>
            )}
          </p>
        </div>
      )}
    </Card>,
  );
}
