import { StatusGlyph, StatusMark } from '@/components/ui/status-mark';
import { ChevronDown, Circle, Workflow } from 'lucide-react';
import { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { NODE_COLORS, NODE_ICONS } from '../agents/workflow/nodeVisuals';
import { formatElapsed } from '../backgroundJobs/BackgroundJobCard';
import { Button } from '../components/ui/button';
import { Collapsible } from '../components/ui/collapsible';
import type { PersonRequestStatus } from '../personRequests/types';
import { WorkflowProgress, WorkflowStep } from './conversationModels';
import { runningStep } from './workflowProgress';
import { cn } from '@/lib/utils';

/** Steps shown under the header while the run works; the header opens to all. */
const LIVE_STEP_LIMIT = 4;

/**
 * The request the run stopped at, for its step (`waiting`): its status as
 * the chat knows it now, and a line about it.
 */
export type RequestStep = {
  status: PersonRequestStatus;
  asked?: boolean;
  detail?: string;
};

type WorkflowRunProgressProps = {
  workflow: WorkflowProgress;
  isStreaming?: boolean;
  /** Once the answer itself streams, only the header stays. */
  hasAnswerText?: boolean;
  /** The request the run stopped at: the list ends at its step. */
  requestStep?: RequestStep;
};

/** Ticks once a second while ``active``, for the elapsed labels. */
function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [active]);
  return now;
}

function formatDuration(ms: number, t: TFunction): string {
  return formatElapsed(Math.round(ms / 1000), t);
}

/**
 * A step left running by a stopped stream never finished: no spinner. The
 * step a run stopped at to ask a person waits (an hourglass) while its
 * request is open, and shows how it ended once it is not: answered,
 * expired, cancelled.
 */
function StatusIcon({
  step,
  active,
  request,
}: {
  step: WorkflowStep;
  active: boolean;
  request?: RequestStep;
}) {
  const { t } = useTranslation();
  if (step.status === 'waiting') {
    const state = request?.status;
    const level =
      state === 'answered'
        ? 'success'
        : state === 'cancelled'
          ? 'neutral'
          : state === 'expired' || request?.asked
            ? 'warning'
            : 'progress';
    return (
      <StatusGlyph
        level={level}
        label={
          state && state !== 'open'
            ? t(`activity.history.status.${state}`)
            : request?.asked
              ? t('conversation.personRequest.needsYourAnswer')
              : t('activity.history.status.waiting')
        }
      />
    );
  }
  if (step.status === 'running')
    return (
      <StatusGlyph
        level={active ? 'progress' : 'neutral'}
        label={t(
          active
            ? 'conversation.inlineSteps.running'
            : 'conversation.workflow.stopped',
        )}
      />
    );
  if (step.status === 'failed')
    return (
      <StatusMark
        level="danger"
        label={t('conversation.inlineSteps.failed')}
        hint={step.error}
        focusable={false}
      />
    );
  return <StatusGlyph level="success" label={t('actions.done')} />;
}

/**
 * One step: status, node icon, title, time and attempts, then a line about
 * its result, or the retry it is on.
 */
function StepRow({
  step,
  now,
  active,
  connector,
  request,
}: {
  step: WorkflowStep;
  now: number;
  active: boolean;
  connector?: boolean;
  request?: RequestStep;
}) {
  const { t } = useTranslation();
  const Icon = NODE_ICONS[step.nodeType] || Circle;
  const working = active && step.status === 'running';
  const waiting = step.status === 'waiting';
  const end = step.endedAt ?? (working ? now : undefined);
  // A step that waits for a person has no time of its own.
  const duration =
    step.startedAt && end && !waiting
      ? formatDuration(end - step.startedAt, t)
      : null;
  const detail = waiting ? request?.detail || step.detail : step.detail;
  return (
    <div className="animate-in fade-in flex items-stretch gap-3 duration-160 ease-out motion-reduce:animate-none">
      <div className="flex flex-col items-center pt-0.5">
        <span className="flex size-4 shrink-0 items-center justify-center">
          <StatusIcon
            step={step}
            active={active}
            request={waiting ? request : undefined}
          />
        </span>
        {connector && <span className="bg-border mt-1 w-px flex-1" />}
      </div>
      <div className="min-w-0 flex-1 pb-3">
        <div className="flex min-w-0 items-center gap-1.5 text-sm">
          <Icon
            aria-hidden
            className={cn(
              'size-3.5 shrink-0',
              NODE_COLORS[step.nodeType] || NODE_COLORS.state,
            )}
          />
          <span
            title={step.title}
            className={cn(
              'min-w-0 truncate',
              working ? 'shimmer-text font-medium' : 'text-foreground',
            )}
          >
            {step.title}
          </span>
          {duration && (
            <span className="text-muted-foreground shrink-0 text-xs tabular-nums">
              {duration}
            </span>
          )}
          {step.attempts && step.attempts > 1 && (
            <span className="text-muted-foreground shrink-0 text-xs tabular-nums">
              {t('conversation.workflow.attempts', { count: step.attempts })}
            </span>
          )}
        </div>
        {step.error ? (
          <p className="text-muted-foreground mt-0.5 text-xs wrap-break-word">
            {step.error}
          </p>
        ) : working && step.attempt ? (
          <p
            className="text-muted-foreground mt-0.5 truncate text-xs"
            title={step.retryError}
          >
            {step.maxAttempts
              ? t('conversation.workflow.retryingOf', {
                  attempt: step.attempt,
                  total: step.maxAttempts,
                })
              : t('conversation.workflow.retrying', {
                  attempt: step.attempt,
                })}
            {step.retryError && ` · ${step.retryError}`}
          </p>
        ) : step.items ? (
          <p className="text-muted-foreground mt-0.5 truncate text-xs">
            {t('conversation.workflow.loopItems', {
              done: step.items.done,
              total: step.items.total,
            })}
            {step.items.failed > 0 &&
              ` · ${t('conversation.workflow.loopItemsFailed', {
                count: step.items.failed,
              })}`}
          </p>
        ) : (
          detail && (
            <p
              className="text-muted-foreground mt-0.5 truncate text-xs"
              title={detail}
            >
              {detail}
            </p>
          )
        )}
      </div>
    </div>
  );
}

function StepList({
  steps,
  now,
  active,
  request,
}: {
  steps: WorkflowStep[];
  now: number;
  active: boolean;
  request?: RequestStep;
}) {
  return (
    <div className="flex flex-col pt-1">
      {steps.map((step, i) => (
        <StepRow
          key={step.nodeId}
          step={step}
          now={now}
          active={active}
          connector={i < steps.length - 1}
          request={request}
        />
      ))}
    </div>
  );
}

/**
 * A workflow agent's run as one row, like a tool call: the header says how far
 * along it is, the latest steps show under it while the run works, and it
 * opens to every step with its time and result.
 */
export default function WorkflowRunProgress({
  workflow,
  isStreaming = false,
  hasAnswerText = false,
  requestStep,
}: WorkflowRunProgressProps) {
  const { t } = useTranslation();
  const [isOpen, setIsOpen] = useState(false);
  const bodyId = useId();
  const failureId = useId();
  const current = runningStep(workflow);
  const isLive = isStreaming && Boolean(current);
  const now = useNow(isLive);
  if (workflow.steps.length === 0) return null;

  const showLiveSteps = isStreaming && !hasAnswerText && !isOpen;
  const position = current
    ? workflow.steps.indexOf(current) + 1
    : workflow.steps.length;
  const first = workflow.steps[0].startedAt;
  const last = workflow.steps.at(-1)?.endedAt;
  const total =
    first && last && !isLive ? formatDuration(last - first, t) : null;
  const failed = workflow.steps.find((s) => s.status === 'failed');
  const failureHint = failed
    ? t('conversation.workflow.failedAt', {
        step: failed.title,
        interpolation: { escapeValue: false },
      })
    : undefined;
  const meta = isLive
    ? workflow.total
      ? t('conversation.workflow.stepOf', {
          step: Math.min(position, workflow.total),
          total: workflow.total,
        })
      : t('conversation.workflow.step', { step: position })
    : t('conversation.workflow.stepCount', { count: workflow.steps.length });

  return (
    <div className="@container my-2 flex w-full min-w-0 flex-col">
      <Button
        place="row"
        type="button"
        variant="ghost"
        onClick={() => setIsOpen(!isOpen)}
        aria-expanded={isOpen}
        aria-controls={bodyId}
        aria-describedby={failed ? failureId : undefined}
        // Line up with the answer when there is room for the inset.
        className="w-fit max-w-full justify-start @sm:ml-3.5 @sm:max-w-[calc(100%-0.875rem)]"
      >
        <Workflow
          aria-hidden
          className={cn('text-muted-foreground', isLive && 'animate-pulse')}
        />
        <span
          className={cn(
            'min-w-0 truncate',
            isLive ? 'shimmer-text' : 'text-muted-foreground',
          )}
        >
          {t('conversation.workflow.title')}
        </span>
        <span className="text-muted-foreground/70 font-normal tabular-nums">
          {meta}
          {total && ` · ${total}`}
        </span>
        {failed && (
          <span className="text-muted-foreground flex shrink-0 items-center gap-1 text-xs">
            <StatusMark
              level="danger"
              focusable={false}
              hint={failureHint}
              label={t('conversation.inlineSteps.failed')}
            />
            <span aria-hidden className="@max-sm:hidden">
              {t('conversation.inlineSteps.failed')}
            </span>
          </span>
        )}
        <ChevronDown
          aria-hidden
          className={cn(
            'text-muted-foreground shrink-0 transition-transform duration-200',
            isOpen && 'rotate-180',
          )}
        />
      </Button>
      {failed && (
        <span id={failureId} className="sr-only">
          {failureHint}
        </span>
      )}
      {showLiveSteps && (
        <div className="mt-1 mr-5 ml-6" role="status" aria-live="polite">
          <StepList
            steps={workflow.steps.slice(-LIVE_STEP_LIMIT)}
            now={now}
            active={isStreaming}
            request={requestStep}
          />
        </div>
      )}
      <Collapsible open={isOpen} id={bodyId} className="mr-5 ml-6">
        <div className="pt-2">
          <StepList
            steps={workflow.steps}
            now={now}
            active={isStreaming}
            request={requestStep}
          />
        </div>
      </Collapsible>
    </div>
  );
}
