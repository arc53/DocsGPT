import { ACTIONS } from '@/components/ui/actions';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import { CalendarClock, CalendarX2 } from 'lucide-react';

import { Button } from '../../components/ui/button';
import { Card } from '../../components/ui/card';
import { StatusTag } from '../../components/ui/status-mark';
import { selectToken } from '../../preferences/preferenceSlice';
import type { AppDispatch, RootState } from '../../store';
import { formatTimestamp } from '../../utils/dateTimeUtils';
import {
  deleteSchedule,
  loadSchedulesForAgent,
  selectScheduleById,
} from './schedulesSlice';
import ScheduleStatusBadge, {
  type ScheduleStatusBadgeStatus,
} from './StatusBadge';

export type SchedulerToolCallCardProps = {
  /** Outcome JSON the scheduler tool returned (action result). */
  result?: unknown;
  /** Action name dispatched by the LLM. */
  actionName: string;
  /** Status of this tool call (pending → completed). */
  status?: string;
  error?: string;
  /** Whether this answer is still streaming, including after this call completes. */
  isLive?: boolean;
  /** Agent id, for live-refresh of the cancel action. */
  agentId?: string;
};

const parseResult = (result: unknown): Record<string, unknown> | null => {
  if (!result) return null;
  if (typeof result === 'object') return result as Record<string, unknown>;
  if (typeof result === 'string') {
    try {
      return JSON.parse(result) as Record<string, unknown>;
    } catch {
      return null;
    }
  }
  return null;
};

/** Tool returns a plain "Error: …" string on failure (cancel-not-found etc). */
export const extractToolError = (result: unknown): string | null => {
  if (typeof result === 'string') {
    const trimmed = result.trim();
    if (trimmed.startsWith('Error:')) {
      return trimmed.slice('Error:'.length).trim();
    }
  }
  return null;
};

/** In-chat card for scheduler.schedule_task with a one-click cancel. */
export default function SchedulerToolCallCard({
  result,
  actionName,
  status,
  error,
  isLive = status === 'pending',
  agentId,
}: SchedulerToolCallCardProps) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const [observedLive] = useState(isLive);
  const [cancelPending, setCancelPending] = useState(false);
  const [cancelFailed, setCancelFailed] = useState(false);
  const parsed = parseResult(result);
  const taskId =
    parsed && typeof parsed.task_id === 'string' ? parsed.task_id : null;
  const runAt =
    parsed && typeof parsed.resolved_run_at === 'string'
      ? parsed.resolved_run_at
      : null;
  const instruction =
    parsed && typeof parsed.instruction === 'string'
      ? parsed.instruction
      : null;
  const cancelling = actionName.startsWith('cancel_scheduled_task');
  const listing = actionName.startsWith('list_scheduled_tasks');
  const pending = status === 'pending';
  const runAtMs = runAt ? Date.parse(runAt) : NaN;
  const [due, setDue] = useState<boolean>(() => runAtMs <= Date.now());

  // The schedule as the store has it (its agent's list, primed below, or the
  // cross-agent one): its status says whether Cancel still applies, even
  // past a run time beat or the worker delayed.
  const schedule = useSelector((state: RootState) =>
    selectScheduleById(state, taskId, agentId),
  );
  const cancelled = useSelector((state: RootState) =>
    Boolean(taskId && state.schedules.cancelledIds?.[taskId] === true),
  );
  // Until the store has it, the run time stands in: once it passes the task
  // has most likely fired. A timer flips it for a card left open on screen.
  useEffect(() => {
    if (Number.isNaN(runAtMs)) return;
    const wait = runAtMs - Date.now();
    if (wait <= 0) {
      setDue(true);
      return;
    }
    // setTimeout overflows past ~24.8 days; a later run never needs it.
    if (wait > 2 ** 31 - 1) return;
    const timer = setTimeout(() => setDue(true), wait);
    return () => clearTimeout(timer);
  }, [runAtMs]);
  const cancellable = schedule
    ? schedule.status === 'active' || schedule.status === 'paused'
    : !Number.isNaN(runAtMs) && !due;

  // Agent-bound chats prime the Schedules tab cache; agentless chats have
  // no per-agent listing, so skip the fetch.
  useEffect(() => {
    if (agentId && taskId && !cancelled)
      dispatch(
        loadSchedulesForAgent({ agentId, token, replay: !observedLive }),
      );
  }, [dispatch, agentId, token, taskId, cancelled, observedLive]);

  const cancel = async () => {
    if (!taskId) return;
    setCancelFailed(false);
    setCancelPending(true);
    try {
      await dispatch(deleteSchedule({ id: taskId, token })).unwrap();
    } catch {
      setCancelFailed(true);
    } finally {
      setCancelPending(false);
    }
  };

  if (status === 'denied' || status === 'skipped' || (pending && !isLive)) {
    return (
      <Card>
        <div className="flex flex-wrap items-center gap-2">
          <CalendarClock
            className="text-muted-foreground size-4 shrink-0"
            aria-hidden
          />
          <span className="font-semibold">
            {t('agents.schedules.toolCard.scheduled')}
          </span>
          {status === 'pending' ? (
            <StatusTag
              level="neutral"
              label={t('conversation.workflow.stopped')}
            />
          ) : (
            <ScheduleStatusBadge status={status} />
          )}
        </div>
      </Card>
    );
  }

  // Tool validation failures can arrive as successful calls returning
  // "Error: …". Executor errors have a status but no required prefix.
  const message =
    error ||
    (typeof parsed?.error === 'string' && parsed.error) ||
    extractToolError(result);
  if (status === 'error' || message) {
    const detail = message || (typeof result === 'string' && result);
    return (
      <Alert variant="destructive">
        <AlertTitle>
          {t(
            cancelling
              ? 'agents.schedules.toolCard.cancelFailed'
              : listing
                ? 'agents.schedules.loadFailed'
                : 'agents.schedules.toolCard.schedulingFailed',
          )}
        </AlertTitle>
        {detail && <AlertDescription>{detail}</AlertDescription>}
      </Alert>
    );
  }

  if (listing && !pending) {
    const tasks = parsed?.tasks;
    if (
      !Array.isArray(tasks) ||
      !tasks.every((task) => typeof task?.task_id === 'string')
    ) {
      return (
        <Alert variant="destructive">
          <AlertTitle>{t('agents.schedules.loadFailed')}</AlertTitle>
        </Alert>
      );
    }
    return (
      <Card>
        <div className="flex items-start gap-3">
          <CalendarClock className="text-muted-foreground mt-0.5 size-4 shrink-0" />
          <div className="flex min-w-0 flex-1 flex-col">
            <p className="font-semibold">
              {t('agents.schedules.toolCard.pendingCount', {
                count: tasks.length,
              })}
            </p>
          </div>
        </div>
        {tasks.length > 0 && (
          <ul className="flex flex-col gap-1 pl-7">
            {tasks.map((task) => (
              <li key={String(task.task_id)}>
                {formatTimestamp(task.resolved_run_at as string)} —{' '}
                {String(task.instruction || task.name || task.task_id)}
              </li>
            ))}
          </ul>
        )}
      </Card>
    );
  }

  // A creation result in history cannot tell us whether a future task is
  // still active. Keep Cancel within its time bounds while the list loads.
  let taskStatus: ScheduleStatusBadgeStatus | undefined;
  if (pending) taskStatus = 'pending';
  else if (cancelled || (cancelling && parsed?.status === 'cancelled'))
    taskStatus = 'cancelled';
  else if (!cancelling && taskId)
    taskStatus =
      schedule?.status ?? (observedLive && cancellable ? 'active' : undefined);
  const Icon = taskStatus === 'cancelled' ? CalendarX2 : CalendarClock;
  return (
    <Card>
      <div className="flex items-start gap-3">
        <Icon
          aria-hidden
          className="text-muted-foreground mt-0.5 size-4 shrink-0"
        />
        <div className="flex min-w-0 flex-1 flex-col">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold">
              {t('agents.schedules.toolCard.scheduled')}
            </span>
            {taskStatus && (
              <ScheduleStatusBadge
                status={taskStatus}
                label={
                  pending && !listing && !cancelling
                    ? t('agents.schedules.toolCard.scheduling')
                    : undefined
                }
                context={schedule}
              />
            )}
          </div>
          {runAt && (
            <span className="text-muted-foreground text-xs">
              {formatTimestamp(runAt)}
            </span>
          )}
        </div>
        {taskId && !pending && !cancelling && !cancelled && cancellable && (
          <Button
            place="row"
            type="button"
            variant="ghost-destructive"
            loading={cancelPending}
            onClick={cancel}
          >
            <ACTIONS.cancelJob.icon />
            {t('agents.schedules.cancel')}
          </Button>
        )}
      </div>
      {cancelFailed && (
        <Alert variant="destructive">
          <AlertDescription>
            {t('agents.schedules.toolCard.cancelFailed')}
          </AlertDescription>
        </Alert>
      )}
      {instruction && (
        <p className="text-muted-foreground pl-7">{instruction}</p>
      )}
    </Card>
  );
}
