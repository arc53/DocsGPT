import { ACTIONS } from '@/components/ui/actions';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import { CalendarClock, CalendarX2 } from 'lucide-react';

import { Button } from '../../components/ui/button';
import { Card } from '../../components/ui/card';
import { selectToken } from '../../preferences/preferenceSlice';
import type { AppDispatch, RootState } from '../../store';
import { formatTimestamp } from '../../utils/dateTimeUtils';
import {
  deleteSchedule,
  loadSchedulesForAgent,
  selectScheduleById,
} from './schedulesSlice';
import ScheduleStatusBadge from './StatusBadge';

export type SchedulerToolCallCardProps = {
  /** Outcome JSON the scheduler tool returned (action result). */
  result?: unknown;
  /** Action name dispatched by the LLM. */
  actionName: string;
  /** Status of this tool call (pending → completed). */
  status?: string;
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
  agentId,
}: SchedulerToolCallCardProps) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const [cancelled, setCancelled] = useState<boolean>(false);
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
  const error =
    parsed && typeof parsed.error === 'string' ? parsed.error : null;
  const runAtMs = runAt ? Date.parse(runAt) : NaN;
  const [due, setDue] = useState<boolean>(() => runAtMs <= Date.now());

  // The schedule as the store has it (its agent's list, primed below, or the
  // cross-agent one): its status says whether Cancel still applies, even
  // past a run time beat or the worker delayed.
  const schedule = useSelector((state: RootState) =>
    selectScheduleById(state, taskId, agentId),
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
    : !due;

  // Agent-bound chats prime the Schedules tab cache; agentless chats have
  // no per-agent listing, so skip the fetch.
  useEffect(() => {
    if (agentId) dispatch(loadSchedulesForAgent({ agentId, token }));
  }, [dispatch, agentId, token]);

  const cancel = async () => {
    if (!taskId) return;
    setCancelFailed(false);
    setCancelled(true);
    try {
      await dispatch(deleteSchedule({ id: taskId, token })).unwrap();
    } catch {
      setCancelled(false);
      setCancelFailed(true);
    }
  };

  if (actionName.startsWith('cancel_scheduled_task')) {
    // The tool returns a plain "Error: …" string when the cancel fails
    // (not found, already terminal, invalid id). Don't claim success.
    const cancelError = extractToolError(result);
    if (cancelError) {
      return (
        <Alert variant="destructive">
          <AlertTitle>{t('agents.schedules.toolCard.cancelFailed')}</AlertTitle>
          <AlertDescription>{cancelError}</AlertDescription>
        </Alert>
      );
    }
    return (
      <Card>
        <div className="flex flex-wrap items-center gap-2">
          <CalendarX2
            className="text-muted-foreground size-4 shrink-0"
            aria-hidden
          />
          <span className="font-semibold">
            {t('agents.schedules.toolCard.scheduled')}
          </span>
          <ScheduleStatusBadge
            status={status === 'pending' ? 'pending' : 'cancelled'}
          />
        </div>
      </Card>
    );
  }

  if (actionName.startsWith('list_scheduled_tasks')) {
    const tasks = Array.isArray(parsed?.tasks)
      ? (parsed?.tasks as Array<Record<string, unknown>>)
      : [];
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

  // ``error`` may be JSON-shaped (``{"error": "…"}``) or a plain
  // ``"Error: …"`` string returned by the tool on validation failures.
  const schedulingError = error || extractToolError(result);
  if (schedulingError) {
    return (
      <Alert variant="destructive">
        <AlertTitle>
          {t('agents.schedules.toolCard.schedulingFailed')}
        </AlertTitle>
        <AlertDescription>{schedulingError}</AlertDescription>
      </Alert>
    );
  }

  const pending = status === 'pending';
  const taskStatus = cancelled
    ? 'cancelled'
    : pending
      ? 'pending'
      : (schedule?.status ?? 'active');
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
            <ScheduleStatusBadge
              status={taskStatus}
              label={
                pending ? t('agents.schedules.toolCard.scheduling') : undefined
              }
              context={schedule}
            />
          </div>
          {runAt && (
            <span className="text-muted-foreground text-xs">
              {formatTimestamp(runAt)}
            </span>
          )}
        </div>
        {taskId && !pending && !cancelled && cancellable && (
          <Button
            place="row"
            type="button"
            variant="ghost-destructive"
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
