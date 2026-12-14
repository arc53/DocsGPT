import { ActionMenu, type MenuOption } from '@/components/ui/dropdown-menu';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { StatusTag } from '@/components/ui/status-mark';
import { ACTIONS } from '@/components/ui/actions';
import RowAction from './RowAction';
import ScheduleStatusBadge from '../agents/schedules/StatusBadge';
import {
  ArrowRight,
  Braces,
  CalendarClock,
  CircleAlert,
  Clock,
  FileUp,
  Globe,
  MessageCircleQuestion,
  MessageSquare,
  Plug,
  Radar,
  RefreshCw,
  Repeat,
  SquareTerminal,
  UserCheck,
  Webhook,
  Workflow,
  Wrench,
  type LucideIcon,
} from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { Link, useNavigate } from 'react-router-dom';

import PageToolbar from '@/components/PageToolbar';
import StatCard from '@/components/StatCard';
import { Avatar } from '@/components/ui/avatar';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { EmptyState } from '@/components/ui/empty-state';
import { ListRow, ListRows } from '@/components/ui/list-row';
import { LoadingState } from '@/components/ui/loading-state';
import { Progress } from '@/components/ui/progress';
import { SectionHeader } from '@/components/ui/section-header';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';

import { agentLogsPath, agentSchedulesPath } from '../agents/paths';
import { setSchedulePaused } from '../agents/schedules/schedulesSlice';
import activityService from '../api/services/activityService';
import { cancelBackgroundJob } from '../backgroundJobs/backgroundSlice';
import { selectActivityReconnects } from '../connectors/connectorsSlice';
import { useClock } from '../hooks/useClock';
import { selectMonitors } from '../monitors/monitorsSlice';
import {
  approvalTitle,
  NO_ESCAPE,
  requestOrigin,
  requestStarterLine,
  requestTime,
  waitingForLabel,
} from '../personRequests/format';
import RequestPanel from '../personRequests/RequestPanel';
import RequestTile from '../personRequests/RequestTile';
import { useRequestParam } from '../personRequests/useRequestParam';
import { selectToken } from '../preferences/preferenceSlice';
import type { AppDispatch } from '../store';
import {
  formatCount,
  formatRelative,
  intlLocale,
} from '../utils/dateTimeUtils';
import {
  loadActivityNow,
  selectActivityError,
  selectActivityNow,
} from './activitySlice';
import { useActivitySummary } from './ActivityNavBadge';
import ReconnectRows from './ReconnectRows';
import { formatElapsed, formatRunTime, workflowStep } from './format';
import {
  ACTIVITY_CALENDAR_PATH,
  ACTIVITY_HISTORY_PATH,
  ACTIVITY_MONITORS_PATH,
  ACTIVITY_SCHEDULES_PATH,
} from './paths';
import type {
  ApprovalItem,
  PausedScheduleItem,
  QuestionItem,
  RequestItem,
  RunningItem,
  RunningKind,
  ScheduleUpNext,
  SyncUpNext,
  UpNextItem,
} from './types';

type Filter = 'all' | 'chats' | 'automations' | 'knowledge';

const FILTER_KINDS: Record<Exclude<Filter, 'all'>, RunningKind[]> = {
  chats: ['chat', 'job'],
  automations: ['api', 'schedule', 'workflow', 'webhook'],
  knowledge: ['ingest'],
};

/** The Needs you tile's sub-line, by the kind that runs out first. */
const SOONEST_KEY = {
  request: 'activity.now.stats.requestExpires',
  approval: 'activity.now.stats.approvalExpires',
  question: 'activity.now.stats.questionExpires',
} as const;

/** Rows of "Up next" and "Watching" before the "All …" link takes over. */
const SIDE_LIST_LIMIT = 6;

const KIND_ICON: Record<RunningKind, LucideIcon> = {
  chat: MessageSquare,
  api: Braces,
  job: Wrench,
  schedule: CalendarClock,
  workflow: Workflow,
  webhook: Webhook,
  ingest: FileUp,
};

/** A row's leading tile: the muted icon tile, or a status-tinted one. */
function KindIcon({
  icon: Icon,
  tone = 'muted',
}: {
  icon: LucideIcon;
  tone?: 'muted' | 'warning' | 'destructive';
}) {
  return (
    <Avatar variant={tone === 'muted' ? 'icon' : tone} size="sm" shape="square">
      <Icon aria-hidden className="size-4" />
    </Avatar>
  );
}

/** Joins the parts of a meta line with a middle dot, skipping empty ones. */
const meta = (...parts: (string | null | undefined | false)[]) =>
  parts.filter(Boolean).join(' · ');

/**
 * Whether a run waits for an answer. One answered but not yet resumed is
 * still `waiting`, with no `waiting_for` left to name.
 */
const isWaiting = (item: RunningItem) =>
  item.status === 'waiting' || Boolean(item.waiting_for);

/**
 * Activity › Now: what runs this minute, what waits for the user, what runs
 * in the next day and what the assistant is watching. The snapshot is kept
 * loaded app-wide (`useActivityLoader`) and refetched after the events that
 * change it.
 */
export default function Now() {
  const { t, i18n } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  const snapshot = useSelector(selectActivityNow);
  const failed = useSelector(selectActivityError);
  const reconnects = useSelector(selectActivityReconnects);
  const monitors = useSelector(selectMonitors);
  const summary = useActivitySummary();
  // Stopwatches need every second; with nothing running (a run that waits
  // for an answer shows none), the overdue marks and "in 5 min" only need
  // the minute.
  const clock = useClock(
    true,
    snapshot?.running.some((item) => !isWaiting(item)) ? 1000 : 30_000,
  );
  const listNames = (names: string[]) =>
    new Intl.ListFormat(intlLocale(i18n.language), {
      type: 'conjunction',
    }).format(names);
  const [filter, setFilter] = useState<Filter>('all');
  // Rows whose Stop / Cancel / Resume is on its way.
  const [pending, setPending] = useState<Record<string, true>>({});
  const [stopError, setStopError] = useState<string | null>(null);
  // The request whose panel is open (`?request=<id>`: a notification or the
  // toast opens it too, in any workspace).
  const { requestId, openRequest, closeRequest } = useRequestParam();
  const panel = (
    <RequestPanel
      requestId={requestId}
      onClose={closeRequest}
      onSettled={() => void dispatch(loadActivityNow('event'))}
    />
  );

  const busy = (id: string) => Boolean(pending[id]);
  const withPending = async (id: string, work: () => Promise<unknown>) => {
    setPending((current) => ({ ...current, [id]: true }));
    try {
      await work();
    } finally {
      setPending((current) => {
        const next = { ...current };
        delete next[id];
        return next;
      });
    }
  };

  if (!snapshot) {
    return (
      <>
        {failed ? (
          <EmptyState
            tone="destructive"
            title={t('activity.now.loadError')}
            onRetry={() => dispatch(loadActivityNow())}
          />
        ) : (
          <LoadingState fill="block" />
        )}
        {panel}
      </>
    );
  }

  const watching = monitors.filter((monitor) => monitor.status === 'active');
  const running =
    filter === 'all'
      ? snapshot.running
      : snapshot.running.filter((item) =>
          FILTER_KINDS[filter].includes(item.kind),
        );
  const firstApproval = snapshot.needs_you.find(
    (item): item is ApprovalItem => item.kind === 'approval',
  );
  // The item that runs out first, of any kind (an older server sends none:
  // then the first approval's).
  const soonest =
    snapshot.stats.soonest_deadline !== undefined
      ? snapshot.stats.soonest_deadline
      : firstApproval?.expires_at
        ? { kind: 'approval' as const, at: firstApproval.expires_at }
        : null;

  const background = snapshot.running.filter(
    (item) => item.kind === 'job',
  ).length;
  // The first run still ahead: an overdue one is due now, not next.
  const next = snapshot.up_next.find(
    (item) => Date.parse(item.next_run_at) >= clock,
  );

  const stop = (item: RunningItem) =>
    withPending(item.id, async () => {
      setStopError(null);
      try {
        await activityService.stopMessage(item.message_id as string, token);
      } catch {
        setStopError(t('activity.now.stopFailed'));
      }
    });

  const runningTitle = (item: RunningItem) =>
    item.title ||
    item.agent_name ||
    t(`activity.kind.${item.kind}`, { defaultValue: item.kind });

  /** "Step 3 of 5", "Draft reply": a workflow run's step, last on the meta line. */
  const stepParts = (item: RunningItem): string[] | null => {
    const step = workflowStep(item.workflow_progress);
    if (!step) return null;
    return [
      step.total
        ? t('activity.now.stepOf', { step: step.step, total: step.total })
        : t('activity.now.step', { step: step.step }),
      step.title ?? '',
    ];
  };

  const runningMeta = (item: RunningItem): string => {
    const kind = t(`activity.kind.${item.kind}`);
    const step = stepParts(item);
    switch (item.kind) {
      case 'chat':
        return meta(
          item.workflow ? t('activity.kind.workflow') : kind,
          item.agent_name,
          ...(step ?? [
            item.status === 'pending'
              ? t('activity.now.thinking')
              : t('activity.now.writing'),
          ]),
        );
      case 'api':
        return meta(
          kind,
          item.workflow ? t('activity.kind.workflow') : null,
          t('activity.now.apiRequests', {
            count: item.count ?? 1,
            formatted: formatCount(item.count ?? 1),
          }),
        );
      case 'job':
        return meta(
          t('activity.now.background'),
          item.job_kind === 'code_exec' ? t('activity.kind.code') : null,
          item.tool_label ?? item.tool_name,
          item.agent_name,
        );
      case 'schedule':
        return meta(
          kind,
          item.agent_name,
          ...(step ?? [
            item.trigger_source === 'manual'
              ? t('activity.now.ranByHand')
              : item.scheduled_for &&
                t('activity.now.due', {
                  ...NO_ESCAPE,
                  time: formatRunTime(item.scheduled_for, clock),
                }),
          ]),
        );
      case 'ingest':
        return meta(
          kind,
          item.operation &&
            t(`activity.now.operation.${item.operation}`, {
              defaultValue: '',
            }),
          item.stage === 'reading'
            ? t('activity.now.reading')
            : item.total_chunks
              ? t('activity.now.chunks', {
                  done: item.embedded_chunks ?? 0,
                  total: item.total_chunks,
                })
              : null,
        );
      default:
        return meta(
          kind,
          item.workflow ? t('activity.kind.workflow') : null,
          ...(step ?? []),
        );
    }
  };

  const openRunning = (item: RunningItem) => {
    switch (item.kind) {
      case 'chat':
      case 'job':
        if (item.conversation_id) navigate(`/c/${item.conversation_id}`);
        break;
      case 'schedule':
        navigate(
          item.agent_id
            ? agentSchedulesPath(item.agent_id)
            : ACTIVITY_SCHEDULES_PATH,
        );
        break;
      case 'ingest':
        navigate('/settings/knowledge');
        break;
      default:
        if (item.agent_id) navigate(agentLogsPath(item.agent_id));
    }
  };

  const canOpen = (item: RunningItem) =>
    item.kind === 'chat' || item.kind === 'job'
      ? Boolean(item.conversation_id)
      : item.kind === 'workflow' ||
          item.kind === 'webhook' ||
          item.kind === 'api'
        ? Boolean(item.agent_id)
        : true;

  const outlineButton = (
    label: string,
    onClick: () => void,
    disabled = false,
    icon: LucideIcon = ACTIONS.review.icon,
  ) => (
    <RowAction
      label={label}
      onClick={onClick}
      disabled={disabled}
      icon={icon}
    />
  );

  const runningRow = (item: RunningItem) => {
    const Icon =
      item.kind === 'job' && item.job_kind === 'code_exec'
        ? SquareTerminal
        : KIND_ICON[item.kind];
    const percent =
      typeof item.progress === 'number'
        ? Math.round(item.progress * 100)
        : null;
    // A workflow's bar says which step it is on; the meta line already
    // counts the steps, so it has no percentage beside it. A run waiting
    // for an answer has neither bar nor stopwatch: it may wait for days.
    const waiting = isWaiting(item);
    const request = item.waiting_for;
    const mine = Boolean(request?.you_can_answer);
    const waitingTag = waiting ? (
      <ScheduleStatusBadge
        status="waiting"
        label={
          mine
            ? t('activity.now.waitingForAnswer')
            : request
              ? waitingForLabel(t, request)
              : t('activity.history.status.waiting')
        }
        context={{ you_can_answer: mine }}
        className="max-w-full"
      />
    ) : null;
    const options: MenuOption[] = [];
    if (canOpen(item) && (item.kind === 'chat' || item.kind === 'job'))
      options.push({
        label: t('activity.now.open'),
        icon: MessageSquare,
        onClick: () => openRunning(item),
      });
    if (item.kind === 'chat' && item.message_id)
      options.push({
        label: t('activity.now.stop'),
        icon: ACTIONS.stop.icon,
        variant: 'destructive',
        onClick: () => void stop(item),
        disabled: busy(item.id),
      });
    if (item.kind === 'job' && item.job_id)
      options.push({
        label: t('activity.now.cancel'),
        icon: ACTIONS.cancelJob.icon,
        variant: 'destructive',
        onClick: () =>
          void withPending(item.id, () =>
            dispatch(cancelBackgroundJob(item.job_id!)),
          ),
        disabled: busy(item.id) || item.cancel_requested,
      });

    const progress = waiting
      ? null
      : (percent ?? workflowStep(item.workflow_progress)?.percent ?? null);
    const tail =
      item.kind === 'job' && (item.status_message || item.output_tail);
    return (
      <li
        key={`${item.kind}:${item.id}`}
        data-kind={item.kind}
        className="grid grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-x-3 gap-y-1 px-4 py-3 sm:grid-cols-[auto_minmax(0,1fr)_auto_auto]"
      >
        <KindIcon icon={Icon} tone={mine ? 'warning' : 'muted'} />
        <div className="min-w-0 flex-1">
          <p className="text-foreground truncate text-sm font-medium">
            {canOpen(item) ? (
              <button
                type="button"
                className="block w-full cursor-pointer truncate text-left hover:underline"
                title={runningTitle(item)}
                onClick={() => openRunning(item)}
              >
                {runningTitle(item)}
              </button>
            ) : (
              runningTitle(item)
            )}
          </p>
          <p className="text-muted-foreground truncate text-xs">
            {runningMeta(item)}
          </p>

          {(progress !== null || tail) && (
            <div className="mt-2 flex items-center gap-3">
              {progress !== null && (
                <Progress size="sm" value={progress} className="max-w-48" />
              )}
              {tail ? (
                <span className="text-muted-foreground truncate font-mono text-xs">
                  {String(tail).split('\n').filter(Boolean).pop()}
                </span>
              ) : (
                percent !== null && (
                  <span className="text-muted-foreground text-xs tabular-nums">
                    {percent}%
                  </span>
                )
              )}
            </div>
          )}
        </div>
        {waiting && (
          <span className="col-start-2 row-start-2 inline-flex min-w-0 sm:col-start-3 sm:row-start-1 sm:max-w-56 sm:self-center">
            {waitingTag}
          </span>
        )}
        <div className="col-start-3 row-start-1 flex shrink-0 items-center gap-2 sm:col-start-4">
          {!waiting && (
            <span className="text-muted-foreground hidden w-12 text-right text-xs tabular-nums sm:inline">
              {formatElapsed(item.started_at, clock)}
            </span>
          )}

          {request &&
            (mine || request.you_can_view !== false) &&
            outlineButton(
              t(mine ? 'activity.now.review' : 'activity.now.viewRequest'),
              () => openRequest(request.request_id),
            )}
          {options.length > 0 && (
            <ActionMenu
              triggerLabel={t('agents.form.buttons.moreActions')}
              options={options}
            />
          )}
        </div>
      </li>
    );
  };

  // A request the caller may answer: drawn like an approval, answered in
  // the panel (H3, H4).
  const requestRow = (item: RequestItem) => (
    <ListRow
      key={item.id}
      data-request-id={item.request_id}
      selected={requestId === item.request_id}
      leading={<RequestTile />}
      title={item.title || t('personRequests.request')}
      description={meta(
        requestOrigin(t, item),
        item.source?.name || item.agent_name,
        requestStarterLine(t, item.trigger, item.starter),
        t('personRequests.answerBy', {
          ...NO_ESCAPE,
          time: requestTime(item.deadline, i18n.language, 'deadline'),
        }),
      )}
      trailing={
        <div className="flex shrink-0 items-center gap-2">
          <Badge variant="neutral" className="hidden sm:inline-flex">
            {t('personRequests.request')}
          </Badge>
          {outlineButton(t('activity.now.review'), () =>
            openRequest(item.request_id),
          )}
        </div>
      }
    />
  );

  const approvalRow = (item: ApprovalItem) => (
    <ListRow
      key={item.id}
      leading={<RequestTile />}
      title={approvalTitle(t, item.tools, i18n.language)}
      description={meta(
        item.title,
        item.agent_name,
        item.expires_at &&
          t('activity.now.expires', {
            ...NO_ESCAPE,
            time: formatRelative(item.expires_at, { future: true }),
          }),
      )}
      trailing={
        <div className="flex shrink-0 items-center gap-2">
          <Badge variant="neutral" className="hidden sm:inline-flex">
            {t('activity.now.approval')}
          </Badge>
          {outlineButton(t('activity.now.review'), () =>
            navigate(`/c/${item.conversation_id}`),
          )}
        </div>
      }
    />
  );

  // A chat paused on the assistant's questions: answered in the chat.
  const questionRow = (item: QuestionItem) => (
    <ListRow
      key={item.id}
      leading={<KindIcon icon={MessageCircleQuestion} tone="warning" />}
      title={t('activity.now.waitingForAnswer')}
      description={meta(
        item.title,
        item.agent_name,
        item.expires_at &&
          t('activity.now.expires', {
            ...NO_ESCAPE,
            time: formatRelative(item.expires_at, { future: true }),
          }),
      )}
      trailing={
        <div className="flex shrink-0 items-center gap-2">
          <Badge variant="neutral" className="hidden sm:inline-flex">
            {t('activity.now.question')}
          </Badge>
          {outlineButton(t('activity.now.answer'), () =>
            navigate(`/c/${item.conversation_id}`),
          )}
        </div>
      }
    />
  );

  const pausedRow = (item: PausedScheduleItem) => (
    <ListRow
      key={item.id}
      leading={<KindIcon icon={CircleAlert} tone="destructive" />}
      title={
        <button
          type="button"
          className="block w-full cursor-pointer truncate text-left hover:underline"
          aria-label={t('activity.now.viewRuns')}
          onClick={() =>
            navigate(
              item.agent_id
                ? agentSchedulesPath(item.agent_id)
                : ACTIVITY_SCHEDULES_PATH,
            )
          }
        >
          {t('activity.now.pausedAfter', {
            ...NO_ESCAPE,
            name: item.title ?? '',
            count: item.failures,
            formatted: formatCount(item.failures),
          })}
        </button>
      }
      description={meta(
        item.agent_name,
        item.last_error_type
          ? t(`activity.now.errorType.${item.last_error_type}`, {
              defaultValue: item.last_error_type,
            })
          : null,
        item.last_failed_at && formatRelative(item.last_failed_at),
      )}
      trailing={
        <div className="flex shrink-0 items-center gap-2">
          {outlineButton(
            t('agents.schedules.resume'),
            () =>
              void withPending(item.id, async () => {
                await dispatch(
                  setSchedulePaused({
                    id: item.schedule_id,
                    action: 'resume',
                    token,
                  }),
                );
                await dispatch(loadActivityNow());
              }),
            busy(item.id),
            ACTIONS.run.icon,
          )}
        </div>
      }
    />
  );

  const upNextLeading = (item: UpNextItem) => (
    <span className="text-foreground w-16 shrink-0 text-xs font-medium tabular-nums">
      {formatRunTime(item.next_run_at, clock)}
    </span>
  );
  const overdue = (
    <StatusTag level="warning" label={t('agents.schedules.stats.overdue')} />
  );

  const upNextName = (item: UpNextItem) =>
    item.kind === 'sync'
      ? t(`activity.now.syncBatch.${item.frequency}`)
      : (item.name ?? '');

  const scheduleUpNextRow = (item: ScheduleUpNext) => (
    <ListRow
      key={item.id}
      interactive
      asChild
      leading={upNextLeading(item)}
      title={item.name ?? ''}
      description={meta(
        item.agent_name ??
          (item.origin_conversation_name
            ? t('activity.now.fromChat', {
                ...NO_ESCAPE,
                name: item.origin_conversation_name,
              })
            : t('activity.schedules.createdInChat')),
        item.runs_in_window > 1
          ? t('activity.now.timesToday', {
              count: item.runs_in_window,
              formatted: formatCount(item.runs_in_window),
            })
          : item.trigger_type === 'once'
            ? t('activity.now.oneTime')
            : null,
      )}
      trailing={
        Date.parse(item.next_run_at) < clock ? (
          overdue
        ) : item.trigger_type === 'once' ? (
          <Clock aria-hidden className="text-muted-foreground size-3.5" />
        ) : (
          <Repeat aria-hidden className="text-muted-foreground size-3.5" />
        )
      }
    >
      <Link
        to={
          item.agent_id
            ? agentSchedulesPath(item.agent_id)
            : ACTIVITY_SCHEDULES_PATH
        }
      />
    </ListRow>
  );

  // "Daily sync · 4 sources" over the source names (D4).
  const syncUpNextRow = (item: SyncUpNext) => (
    <ListRow
      key={item.id}
      interactive
      asChild
      leading={upNextLeading(item)}
      title={meta(
        upNextName(item),
        t('activity.now.syncSources', {
          count: item.sources.length,
          formatted: formatCount(item.sources.length),
        }),
      )}
      description={meta(
        listNames(item.sources),
        item.blocked.length > 0 &&
          t('activity.now.syncBlocked', {
            count: item.blocked.length,
            formatted: formatCount(item.blocked.length),
          }),
      )}
      trailing={
        Date.parse(item.next_run_at) < clock ? (
          overdue
        ) : (
          <RefreshCw aria-hidden className="text-muted-foreground size-3.5" />
        )
      }
    >
      <Link to="/settings/knowledge" />
    </ListRow>
  );

  const upNextRow = (item: UpNextItem) =>
    item.kind === 'sync' ? syncUpNextRow(item) : scheduleUpNextRow(item);

  const sideHeader = (title: string, to: string, link: string) => (
    <SectionHeader
      className="mb-3"
      title={title}
      actions={
        <Button variant="link" size="inline" asChild>
          <Link to={to}>
            {link}
            <ArrowRight aria-hidden className="size-3" />
          </Link>
        </Button>
      }
    />
  );

  return (
    <>
      <PageToolbar intro={t('activity.now.subtitle')} />
      <div className="@container flex flex-col gap-10">
        <div className="grid grid-cols-1 gap-4 @[21rem]:grid-cols-2 @[45rem]:grid-cols-4">
          <StatCard
            label={t('activity.now.stats.running')}
            value={summary.running}
            sub={
              meta(
                background > 0 &&
                  t('activity.now.stats.background', {
                    count: background,
                    formatted: formatCount(background),
                  }),
                summary.waiting > 0 &&
                  t('activity.now.stats.waiting', {
                    count: summary.waiting,
                    formatted: formatCount(summary.waiting),
                  }),
              ) || undefined
            }
          />
          <StatCard
            label={t('activity.now.stats.needsYou')}
            value={summary.needsYou}
            valueTone={summary.needsYou > 0 ? 'warning' : undefined}
            sub={
              soonest
                ? t(SOONEST_KEY[soonest.kind], {
                    ...NO_ESCAPE,
                    time: formatRelative(soonest.at, { future: true }),
                  })
                : undefined
            }
          />
          <StatCard
            label={t('activity.now.stats.next24h')}
            value={snapshot.stats.next_24h}
            sub={
              next
                ? t('activity.now.stats.nextAt', {
                    ...NO_ESCAPE,
                    time: formatRunTime(next.next_run_at, clock),
                    name: upNextName(next),
                  })
                : undefined
            }
          />
          <StatCard
            label={t('activity.now.stats.failed')}
            value={snapshot.stats.failed_24h}
            tone={snapshot.stats.failed_24h > 0 ? 'destructive' : 'default'}
            valueTone={
              snapshot.stats.failed_24h > 0 ? 'destructive' : undefined
            }
            sub={
              snapshot.stats.failed_24h > 0 ? (
                <Button
                  variant="link"
                  size="inline"
                  asChild
                  // eslint-disable-next-line shadcn/no-restyle -- keeps the tile's destructive tone at hint size
                  className="text-destructive text-xs font-normal"
                >
                  <Link to={ACTIVITY_HISTORY_PATH}>
                    <span className="text-left whitespace-normal">
                      {t('activity.now.stats.viewInHistory')}
                    </span>
                    <ArrowRight aria-hidden className="size-3" />
                  </Link>
                </Button>
              ) : undefined
            }
          />
        </div>

        {summary.needsYou > 0 && (
          <section>
            <SectionHeader
              className="mb-3"
              title={t('activity.now.needsYou')}
              count={summary.needsYou}
            />
            <Card variant="subtle" padding="none" className="overflow-hidden">
              <ListRows>
                {snapshot.needs_you.map((item) =>
                  item.kind === 'request'
                    ? requestRow(item)
                    : item.kind === 'approval'
                      ? approvalRow(item)
                      : item.kind === 'question'
                        ? questionRow(item)
                        : pausedRow(item),
                )}
                <ReconnectRows
                  connections={reconnects}
                  leading={<KindIcon icon={Plug} tone="warning" />}
                />
              </ListRows>
            </Card>
          </section>
        )}

        <section>
          <SectionHeader
            className="mb-3"
            title={t('activity.now.runningTitle')}
            count={snapshot.running.length}
            actions={
              <ToggleGroup
                type="single"
                size="xs"
                value={filter}
                aria-label={t('activity.now.filter')}
                onValueChange={(value) => value && setFilter(value as Filter)}
              >
                {(['all', 'chats', 'automations', 'knowledge'] as const).map(
                  (value) => (
                    <ToggleGroupItem key={value} value={value}>
                      {t(`activity.now.filters.${value}`)}
                    </ToggleGroupItem>
                  ),
                )}
              </ToggleGroup>
            }
          />
          {stopError && (
            <Alert variant="destructive" className="mb-3">
              <AlertDescription>{stopError}</AlertDescription>
            </Alert>
          )}
          <Card variant="subtle" padding="none" className="overflow-hidden">
            {running.length === 0 ? (
              <EmptyState
                size="sm"
                illustration="none"
                title={t('activity.now.nothingRunning')}
              />
            ) : (
              <ul className="divide-border divide-y">
                {running.map(runningRow)}
              </ul>
            )}
          </Card>
        </section>

        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          <section>
            {sideHeader(
              t('activity.now.upNext'),
              ACTIVITY_CALENDAR_PATH,
              t('activity.now.openCalendar'),
            )}
            <Card variant="subtle" padding="none" className="overflow-hidden">
              {snapshot.up_next.length === 0 ? (
                <EmptyState
                  size="sm"
                  illustration="none"
                  title={t('activity.now.nothingPlanned')}
                />
              ) : (
                <ListRows>
                  {snapshot.up_next.slice(0, SIDE_LIST_LIMIT).map(upNextRow)}
                </ListRows>
              )}
            </Card>
          </section>
          <section>
            {sideHeader(
              t('activity.now.watching'),
              ACTIVITY_MONITORS_PATH,
              t('activity.now.allMonitors'),
            )}
            <Card variant="subtle" padding="none" className="overflow-hidden">
              {watching.length === 0 ? (
                <EmptyState
                  size="sm"
                  illustration="none"
                  title={t('activity.now.nothingWatched')}
                />
              ) : (
                <ListRows>
                  {watching.slice(0, SIDE_LIST_LIMIT).map((monitor) => (
                    <ListRow
                      key={monitor.monitor_id}
                      interactive={Boolean(monitor.conversation_id)}
                      asChild={Boolean(monitor.conversation_id)}
                      leading={
                        <KindIcon
                          icon={
                            monitor.source_type === 'webpage'
                              ? Globe
                              : monitor.source_type === 'webhook'
                                ? Webhook
                                : monitor.source_type === 'approval'
                                  ? UserCheck
                                  : monitor.source_type === 'ingest'
                                    ? RefreshCw
                                    : Radar
                          }
                        />
                      }
                      title={monitor.description || t('monitors.untitled')}
                      description={meta(
                        t(`monitors.source.${monitor.source_type}`),
                        monitor.interval
                          ? t('monitors.every', {
                              ...NO_ESCAPE,
                              interval: monitor.interval,
                            })
                          : t('monitors.onEvent'),
                        monitor.last_checked_at &&
                          t('activity.now.checked', {
                            ...NO_ESCAPE,
                            time: formatRelative(monitor.last_checked_at),
                          }),
                      )}
                    >
                      {monitor.conversation_id ? (
                        <Link to={`/c/${monitor.conversation_id}`} />
                      ) : undefined}
                    </ListRow>
                  ))}
                </ListRows>
              )}
            </Card>
          </section>
        </div>
      </div>
      {panel}
    </>
  );
}
