import RowAction from '../../activity/RowAction';
import { StatusTag } from '@/components/ui/status-mark';
import { ACTIONS } from '@/components/ui/actions';
import {
  ChevronDown,
  Clock,
  History,
  Pause,
  Play,
  Repeat,
  Wallet,
} from 'lucide-react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { Card } from '../../components/ui/card';
import { ActionMenu, type MenuOption } from '../../components/ui/dropdown-menu';
import { cn } from '@/lib/utils';
import { paidByText, pauseReasonText, payerOf } from '../../payer/pauseReason';
import { isPausedFor } from '../../payer/types';
import { formatDateTime, formatRelative } from '../../utils/dateTimeUtils';
import type { Schedule, ScheduleRun } from '../types/schedule';
import RunLog from './RunLog';
import ScheduleStatusBadge from './StatusBadge';
import { formatCron } from './cronBuilder';

// Timezones and dates carry slashes: React escapes on render, so i18next
// must not escape them first.
const NO_ESCAPE = { interpolation: { escapeValue: false } } as const;

export type ScheduleRowProps = {
  schedule: Schedule;
  /** Whether the run log is open under the row. */
  expanded: boolean;
  onToggleRuns: (scheduleId: string) => void;
  onEdit: (schedule: Schedule) => void;
  onSetPaused: (schedule: Schedule, paused: boolean) => void;
  onRunNow: (schedule: Schedule) => void;
  onDelete: (schedule: Schedule) => void;
  onSelectRun: (run: ScheduleRun) => void;
  /**
   * Asks to make the reader the schedule's payer. Offered only when the
   * server says the reader may (`can_take_over`).
   */
  onTakeOver?: (schedule: Schedule) => void;
  /** The reader's user id, so their own payment reads "Paid by you". */
  viewerId?: string | null;
  /** The team the page is in, for "Dana left Operations…". */
  teamName?: string | null;
  /** A last item on the meta line (the chat an agentless schedule came from). */
  extraMeta?: ReactNode;
};

/**
 * A schedule title opens the run log. Run now is available on recurring
 * schedules, with other permitted actions in the menu. A payer pause
 * replaces Run now with an explanation beside the status.
 *
 * Args:
 *   schedule: The schedule to show.
 *   expanded: Whether its run log is open.
 *   onToggleRuns: Opens or closes the run log.
 *   onEdit: Opens the schedule form.
 *   onSetPaused: Pauses (true) or resumes (false) a recurring schedule.
 *   onRunNow: Runs the schedule once now.
 *   onDelete: Asks to delete the schedule (or cancel a one-time task).
 *   onSelectRun: Opens a run's details.
 *   onTakeOver: Asks to take the schedule over.
 *   viewerId: The reader's user id.
 *   teamName: The current team's name.
 *   extraMeta: Appended to the meta line.
 */
export default function ScheduleRow({
  schedule,
  expanded,
  onToggleRuns,
  onEdit,
  onSetPaused,
  onRunNow,
  onDelete,
  onSelectRun,
  onTakeOver,
  viewerId,
  teamName,
  extraMeta,
}: ScheduleRowProps) {
  const { t, i18n } = useTranslation();
  const recurring = schedule.trigger_type === 'recurring';
  const active = schedule.status === 'active';
  const paused = schedule.status === 'paused';
  const title = schedule.name || schedule.instruction.slice(0, 80);
  // Paused for its payer: still active, but each run is skipped until the
  // reason clears or someone takes it over. The server reports it only on an
  // active schedule.
  const payerPause =
    active && isPausedFor(schedule.paused_for) ? schedule.paused_for : null;
  const canTakeOver = Boolean(schedule.can_take_over && onTakeOver);
  const payer = payerOf(schedule.paid_by, viewerId);
  const paidBy = paidByText(t, schedule.paid_by, viewerId);
  const pauseReason = payerPause
    ? pauseReasonText(t, payerPause, payer.label, teamName, {
        you: payer.you,
        language: i18n?.language,
      })
    : '';

  const takeOver: MenuOption = {
    label: t('payer.common.takeOver.submit'),
    icon: Wallet,
    onClick: () => onTakeOver?.(schedule),
  };
  const menuTakeOver: MenuOption[] = canTakeOver ? [takeOver] : [];

  const edit: MenuOption = {
    label: t('agents.schedules.edit'),
    icon: ACTIONS.edit.icon,
    onClick: () => onEdit(schedule),
  };
  const remove: MenuOption = {
    label: t('agents.schedules.delete'),
    icon: ACTIONS.delete.icon,
    variant: 'destructive',
    onClick: () => onDelete(schedule),
  };
  const menu: MenuOption[] = recurring
    ? active
      ? [
          edit,
          {
            label: t('agents.schedules.pause'),
            icon: Pause,
            onClick: () => onSetPaused(schedule, true),
          },
          ...menuTakeOver,
          remove,
        ]
      : paused
        ? [
            edit,
            {
              label: t('agents.schedules.resume'),
              icon: Play,
              onClick: () => onSetPaused(schedule, false),
            },
            ...menuTakeOver,
            remove,
          ]
        : [remove]
    : active
      ? [
          edit,
          ...menuTakeOver,
          {
            label: t('agents.schedules.cancelTask'),
            icon: ACTIONS.delete.icon,
            variant: 'destructive',
            onClick: () => onDelete(schedule),
          },
        ]
      : [remove];

  const meta: { icon: typeof Clock; text: string }[] = [];
  if (recurring) {
    meta.push({
      icon: Repeat,
      text: `${formatCron(schedule.cron, t)}, ${schedule.timezone}`,
    });
    // A paused schedule's next run would be skipped, so it isn't promised.
    if (active && !payerPause && schedule.next_run_at) {
      meta.push({
        icon: Clock,
        text: t('agents.schedules.meta.nextRun', {
          ...NO_ESCAPE,
          // A past next run (the scheduler is behind) reads as a date, not
          // "… ago".
          time:
            Date.parse(schedule.next_run_at) > Date.now()
              ? formatRelative(schedule.next_run_at, { future: true })
              : formatDateTime(schedule.next_run_at),
        }),
      });
    }
  } else if (schedule.run_at) {
    meta.push({
      icon: Clock,
      text: t('agents.schedules.meta.runsAt', {
        ...NO_ESCAPE,
        time: `${formatDateTime(schedule.run_at)}, ${schedule.timezone}`,
      }),
    });
  }
  if (schedule.last_run_at) {
    meta.push({
      icon: History,
      text: t('agents.schedules.meta.lastRun', {
        ...NO_ESCAPE,
        time: formatRelative(schedule.last_run_at),
      }),
    });
  }
  if (paidBy) meta.push({ icon: Wallet, text: paidBy });

  return (
    <Card variant="subtle" padding="none" data-schedule-id={schedule.id}>
      <div className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-2 gap-y-1 p-4">
        <div className="contents sm:col-start-1 sm:flex sm:min-w-0 sm:flex-wrap sm:items-center sm:gap-2">
          <button
            type="button"
            className="flex min-w-0 cursor-pointer items-center gap-1 text-left font-medium wrap-break-word hover:underline"
            aria-label={`${title} · ${expanded ? t('agents.schedules.hideRuns') : t('agents.schedules.showRuns')}`}
            aria-expanded={expanded}
            onClick={() => onToggleRuns(schedule.id)}
          >
            {title}
            <ChevronDown
              aria-hidden
              className={cn(
                'text-muted-foreground size-4 shrink-0 transition-transform duration-200',
                expanded && 'rotate-180',
              )}
            />
          </button>
          <div className="col-span-full flex min-w-0 flex-wrap items-center gap-2 sm:contents">
            <ScheduleStatusBadge status={schedule.status} context={schedule} />
            {payerPause && pauseReason && (
              <span
                className="text-muted-foreground text-xs"
                data-pause-reason={payerPause.reason}
              >
                {pauseReason}
              </span>
            )}
            {active &&
              !payerPause &&
              schedule.consecutive_failure_count > 0 && (
                <StatusTag
                  level="danger"
                  label={t('agents.schedules.failureStreak', {
                    count: schedule.consecutive_failure_count,
                  })}
                />
              )}
          </div>
        </div>
        <div className="col-span-full flex min-w-0 flex-col gap-1 sm:col-span-1 sm:col-start-1">
          {schedule.name && (
            <p
              className="text-muted-foreground line-clamp-1 text-sm"
              title={schedule.instruction}
            >
              {schedule.instruction}
            </p>
          )}
          {(meta.length > 0 || extraMeta) && (
            <p className="text-muted-foreground flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
              {meta.map(({ icon: Icon, text }) => (
                <span key={text} className="inline-flex items-center gap-1">
                  <Icon aria-hidden className="size-3.5 shrink-0" />
                  {text}
                </span>
              ))}
              {extraMeta}
            </p>
          )}
        </div>
        <div className="col-start-2 row-start-1 flex shrink-0 items-center gap-1 sm:row-span-2">
          {!payerPause && recurring && (active || paused) && (
            <RowAction
              label={t('agents.schedules.runNow')}
              icon={ACTIONS.run.icon}
              onClick={() => onRunNow(schedule)}
            />
          )}
          <ActionMenu
            triggerLabel={t('agents.schedules.actions')}
            options={menu}
          />
        </div>
      </div>
      {expanded && (
        <div className="border-border border-t">
          <RunLog scheduleId={schedule.id} onSelect={onSelectRun} />
        </div>
      )}
    </Card>
  );
}
