import ScheduleStatusBadge from '../agents/schedules/StatusBadge';
import {
  Brain,
  CalendarClock,
  Radar,
  SquareTerminal,
  UserCheck,
  Webhook,
  Workflow,
  type LucideIcon,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import PageToolbar from '@/components/PageToolbar';
import SearchInput from '@/components/SearchInput';
import { Button } from '@/components/ui/button';
import { EmptyState } from '@/components/ui/empty-state';
import { LoadMoreStatus } from '@/components/ui/load-more-status';
import { LoadingState } from '@/components/ui/loading-state';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { cn } from '@/lib/utils';

import RunDetailDrawer from '../agents/schedules/RunDetailDrawer';
import type { ScheduleRun } from '../agents/types/schedule';
import activityService from '../api/services/activityService';
import schedulesService from '../api/services/schedulesService';
import JobResultPanel from '../backgroundJobs/JobResultPanel';
import { showActionToast } from '../notifications/actionToastSlice';
import { isFirstAnswer, NO_ESCAPE } from '../personRequests/format';
import RequestPanel from '../personRequests/RequestPanel';
import { useRequestParam } from '../personRequests/useRequestParam';
import { selectToken } from '../preferences/preferenceSlice';
import TraceSheet from '../settings/traces/TraceSheet';
import type { TraceRef } from '../settings/types';
import type { AppDispatch } from '../store';
import {
  EMPTY_VALUE,
  formatClock,
  formatCount,
  headingLocale,
  intlLocale,
} from '../utils/dateTimeUtils';
import { selectActivityRevision } from './activitySlice';
import { addDays, dayKey, startOfDay } from './calendar/dates';
import { formatWait } from './format';
import type { HistoryKind, HistoryRun } from './historyTypes';

const PAGE_SIZE = 50;
/** Typing settles this long before the list reloads. */
const SEARCH_DEBOUNCE_MS = 300;

const KIND_ICON: Record<HistoryKind, LucideIcon> = {
  schedule: CalendarClock,
  webhook: Webhook,
  workflow: Workflow,
  job: SquareTerminal,
  monitor: Radar,
  request: UserCheck,
  memory: Brain,
};

const KIND_FILTERS = [
  'all',
  'schedule',
  'webhook',
  'workflow',
  'request',
  'job',
  'monitor',
  'memory',
] as const;
const STATUS_FILTERS = [
  'all',
  'failed',
  'success',
  'skipped',
  'cancelled',
  'answered',
  'expired',
  'denied',
] as const;

/** Look-back choices, in days (scheduled runs are kept 90 days by default). */
const PERIODS = ['7', '30', '90'] as const;

/**
 * "8.2s", "2m 10s", "1h 4m", "3d 0h" in English, with the units in the
 * reader's language; empty when unknown (a skipped run has none). Days, so a
 * request that waited three days does not read "72h 0m".
 */
export function formatDuration(
  ms: number | null | undefined,
  locale: string = intlLocale(),
): string {
  if (ms === null || ms === undefined || ms <= 0) return '';
  const unit = (value: number, name: string, digits = 0) =>
    new Intl.NumberFormat(locale, {
      style: 'unit',
      unit: name,
      unitDisplay: 'narrow',
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    }).format(value);
  if (ms < 10_000) return unit(ms / 1000, 'second', 1);
  // Whole seconds before splitting, so 119.6 s reads 2m 0s, not 1m 60s.
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return unit(seconds, 'second');
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60)
    return `${unit(minutes, 'minute')} ${unit(seconds % 60, 'second')}`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24)
    return `${unit(hours, 'hour')} ${unit(minutes % 60, 'minute')}`;
  return `${unit(Math.floor(hours / 24), 'day')} ${unit(hours % 24, 'hour')}`;
}

/**
 * The runs of `page` not already in `listed`. Ids are unique per kind only.
 * Newer runs shift the server's offsets, so an overlapping refresh and
 * Load more can both bring the same run.
 */
function unseen(listed: HistoryRun[], page: HistoryRun[]): HistoryRun[] {
  const seen = new Set(listed.map((run) => `${run.kind}:${run.id}`));
  return page.filter((run) => !seen.has(`${run.kind}:${run.id}`));
}

/**
 * `listed` with a refreshed first page merged in: a run listed already takes
 * its refreshed copy (a webhook delivery keeps its id when it resumes, with
 * a new status, last trace and end), new runs go on top, and a run whose end
 * moved goes before the first one that ended before it (newest first, as
 * the server lists them); the rest keep their places.
 */
function mergeHead(listed: HistoryRun[], page: HistoryRun[]): HistoryRun[] {
  const refreshed = new Map(page.map((run) => [`${run.kind}:${run.id}`, run]));
  const moved: HistoryRun[] = [];
  const next = unseen(listed, page);
  for (const run of listed) {
    const copy = refreshed.get(`${run.kind}:${run.id}`);
    if (copy && copy.at !== run.at) moved.push(copy);
    else next.push(copy ?? run);
  }
  for (const run of moved) {
    const at = Date.parse(run.at);
    const before = next.findIndex((other) => Date.parse(other.at) < at);
    next.splice(before === -1 ? next.length : before, 0, run);
  }
  return next;
}

/**
 * Activity › History: finished runs of every kind, newest first, grouped by
 * day. A scheduled run opens its details, a webhook or workflow run its
 * trace, a background job its result, and a monitor wake its chat. Settings › Logs
 * stays the raw, technical log.
 */
export default function History() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const revision = useSelector(selectActivityRevision);

  const [kind, setKind] = useState<(typeof KIND_FILTERS)[number]>('all');
  const [status, setStatus] = useState<(typeof STATUS_FILTERS)[number]>('all');
  const [period, setPeriod] = useState<(typeof PERIODS)[number]>('30');
  const [search, setSearch] = useState('');
  const [query, setQuery] = useState('');
  // Rows and "more to load" change together: a refresh that finds a gap
  // replaces both, one that merges keeps the tail's `hasMore`.
  // The list remembers the filters it was loaded under: under others it is
  // not shown (a new filter loads, then fails, on its own), so a Retry starts
  // that filter over instead of appending to the last one's runs.
  const [list, setList] = useState<{
    key: string;
    runs: HistoryRun[];
    hasMore: boolean;
  } | null>(null);
  const filterKey = [kind, status, query, period].join('|');
  const shown = list?.key === filterKey ? list : null;
  const runs = shown?.runs ?? null;
  const hasMore = shown?.hasMore ?? false;
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [activeRun, setActiveRun] = useState<ScheduleRun | null>(null);
  const [activeJob, setActiveJob] = useState<HistoryRun | null>(null);
  const [trace, setTrace] = useState<{
    ref: TraceRef;
    agentId?: string;
  } | null>(null);
  // A request row opens its panel, in its answered state (`?request=<id>`).
  const { requestId, openRequest, closeRequest } = useRequestParam();

  useEffect(() => {
    const timer = window.setTimeout(() => setQuery(search), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [search]);

  const fetchPage = useCallback(
    (offset: number) =>
      activityService.history(
        {
          kind: kind === 'all' ? undefined : kind,
          status: status === 'all' ? undefined : status,
          q: query || undefined,
          days: Number(period),
          limit: PAGE_SIZE,
          offset,
        },
        token,
      ),
    [kind, status, query, period, token],
  );

  // Each first-page load starts a new generation; an answer from an older
  // one (a filter since changed, a superseded reload) is dropped.
  const generation = useRef(0);

  /** First page (`offset` 0) replaces the list; a later one appends. */
  const load = useCallback(
    async (offset: number) => {
      const gen = offset === 0 ? ++generation.current : generation.current;
      setLoading(true);
      setFailed(false);
      try {
        const page = await fetchPage(offset);
        if (gen !== generation.current) return;
        setList((current) => ({
          key: filterKey,
          runs:
            offset === 0 || current?.key !== filterKey
              ? page.runs
              : [...current.runs, ...unseen(current.runs, page.runs)],
          hasMore: page.has_more,
        }));
      } catch {
        if (gen === generation.current) setFailed(true);
      } finally {
        if (gen === generation.current) setLoading(false);
      }
    },
    [fetchPage, filterKey],
  );

  /**
   * Puts runs that finished since the last look on top, and updates the
   * listed ones it brings again, keeping the pages already loaded. Quiet: no spinner, and a failure waits for the next one.
   */
  const listRef = useRef(list);
  listRef.current = list;
  // Refreshes overlap when activity moves twice quickly; only the latest one
  // applies, so an older answer arriving last can't put stale runs back.
  const refreshSeq = useRef(0);
  const refreshHead = useCallback(async () => {
    const gen = generation.current;
    const seq = ++refreshSeq.current;
    try {
      const page = await fetchPage(0);
      if (gen !== generation.current || seq !== refreshSeq.current) return;
      const current = listRef.current;
      if (current !== null && current.key !== filterKey) return;
      // Nothing in common: more than a page landed (or nothing was listed),
      // so a merge would leave a gap. Start over from this page, as a new
      // generation: a Load more still out asked for an offset of the old
      // list, and its answer would skip the runs in between.
      if (
        current === null ||
        (page.runs.length > 0 &&
          unseen(current.runs, page.runs).length === page.runs.length)
      ) {
        generation.current += 1;
        setList({ key: filterKey, runs: page.runs, hasMore: page.has_more });
        setLoading(false);
        setFailed(false);
        return;
      }
      // Merged against the latest list: a page may have landed meanwhile.
      setList((latest) => {
        if (latest === null || latest.key !== filterKey) return latest;
        return { ...latest, runs: mergeHead(latest.runs, page.runs) };
      });
    } catch {
      // The next change in activity tries again.
    }
  }, [fetchPage, filterKey]);

  useEffect(() => {
    void load(0);
  }, [load]);

  // New runs land after the events that refetch the Now snapshot, which
  // moves `revision`. Only that acts here; filters reload through `load`.
  const seenRevision = useRef(revision);
  const loaded = shown !== null;
  useEffect(() => {
    if (revision === seenRevision.current) return;
    seenRevision.current = revision;
    if (loaded) void refreshHead();
    else void load(0);
  }, [revision, loaded, load, refreshHead]);

  // A schedule lookup can outlive the selection, including a request opened
  // via the URL. Only the latest selection may open a drawer or show an error.
  const detailSeq = useRef(0);
  useEffect(() => {
    return () => {
      detailSeq.current += 1;
    };
  }, [filterKey, requestId, token]);

  const open = async (run: HistoryRun) => {
    const seq = ++detailSeq.current;
    if (run.kind === 'request') {
      openRequest(run.request?.id ?? run.id);
    } else if (run.kind === 'job') {
      setActiveJob(run);
    } else if (run.kind === 'schedule' && run.schedule_id) {
      try {
        const { run: detail } = await schedulesService.getRun(
          run.schedule_id,
          run.id,
          token,
        );
        if (seq === detailSeq.current) setActiveRun(detail);
      } catch {
        if (seq !== detailSeq.current) return;
        dispatch(
          showActionToast({
            variant: 'destructive',
            message: t('activity.history.runLoadError'),
          }),
        );
      }
    } else if (run.kind === 'webhook' && run.trace_id) {
      setTrace({
        ref: { field: 'id', value: run.trace_id },
        agentId: run.agent_id ?? undefined,
      });
    } else if (run.kind === 'workflow' && run.workflow_run_id) {
      setTrace({
        ref: { field: 'workflow_run_id', value: run.workflow_run_id },
      });
    } else if (run.conversation_id) {
      navigate(`/c/${run.conversation_id}`);
    }
  };

  const canOpen = (run: HistoryRun) =>
    run.kind === 'request' ||
    run.kind === 'job' ||
    (run.kind === 'schedule' && Boolean(run.schedule_id)) ||
    (run.kind === 'webhook' && Boolean(run.trace_id)) ||
    (run.kind === 'workflow' && Boolean(run.workflow_run_id)) ||
    Boolean(run.conversation_id);

  const today = startOfDay(new Date());
  const dayLabel = (date: Date) => {
    const day = startOfDay(date);
    if (dayKey(day) === dayKey(today)) return t('activity.calendar.today');
    if (dayKey(day) === dayKey(addDays(today, -1)))
      return t('activity.history.yesterday');
    return new Intl.DateTimeFormat(headingLocale(i18n.language), {
      weekday: 'long',
      day: 'numeric',
      month: 'long',
    }).format(day);
  };

  /**
   * The muted line under a row's title: who answered a request and their
   * comment, or that nobody did; how long a run waited for answers; which
   * memory files an agent changed, and why it could not.
   */
  const subline = (run: HistoryRun): string | null => {
    if (run.kind === 'memory') {
      const saved = (run.memory_changes ?? []).map((change) => {
        const file = t(`activity.history.memory.${change.action}`, {
          ...NO_ESCAPE,
          path: change.path,
        });
        return change.text ? `${file}: ${change.text}` : file;
      });
      if (run.status === 'failed')
        saved.push(
          t(`activity.history.memory.errors.${run.error_type}`, {
            defaultValue: t('activity.history.memory.errors.model_failed'),
          }),
        );
      return saved.join(' · ') || null;
    }
    const request = run.request;
    if (run.kind === 'request' && request) {
      if (run.status === 'answered' && request.answer) {
        const by = t('activity.history.answeredBy', {
          ...NO_ESCAPE,
          answer: request.answer.label ?? request.answer.id,
          name: request.answered_by?.label ?? '',
        });
        return request.comment
          ? `${by} · ${t('personRequests.quoted', { ...NO_ESCAPE, text: request.comment })}`
          : by;
      }
      if (run.status === 'expired') {
        const time = formatWait(t, run.duration_ms);
        return time
          ? t('activity.history.noAnswerIn', { ...NO_ESCAPE, time })
          : null;
      }
      return null;
    }
    const waited = formatWait(t, run.waited_ms);
    return waited
      ? t('activity.history.waited', { ...NO_ESCAPE, time: waited })
      : null;
  };

  const trigger = (run: HistoryRun) =>
    run.trigger
      ? t(`activity.history.trigger.${run.trigger}`, {
          defaultValue: run.trigger,
        })
      : EMPTY_VALUE;

  const rows: React.ReactNode[] = [];
  let lastDay = '';
  for (const run of runs ?? []) {
    const at = new Date(run.at);
    const key = dayKey(at);
    if (key !== lastDay) {
      lastDay = key;
      rows.push(
        <TableRow key={`day:${key}`}>
          <TableCell
            colSpan={8}
            className="text-muted-foreground text-xs font-semibold"
          >
            {dayLabel(at)}
          </TableCell>
        </TableRow>,
      );
    }
    const Icon = KIND_ICON[run.kind] ?? Workflow;
    const clickable = canOpen(run);
    const answer =
      run.kind === 'request' && run.status === 'answered'
        ? run.request?.answer
        : null;
    const below = subline(run);
    const names = [run.agent_name, run.conversation_name]
      .filter(Boolean)
      .join(' · ');
    rows.push(
      <TableRow
        key={`${run.kind}:${run.id}`}
        data-kind={run.kind}
        data-request-id={run.kind === 'request' ? run.id : undefined}
        selected={
          (run.kind === 'request' && requestId === run.id) ||
          (run.kind === 'job' && activeJob?.id === run.id)
        }
        onClick={clickable ? () => void open(run) : undefined}
      >
        <TableCell className="text-muted-foreground tabular-nums">
          {formatClock(at)}
        </TableCell>
        <TableCell className="font-medium">
          <span className="line-clamp-1" title={run.title || undefined}>
            {run.title ||
              (run.kind === 'job'
                ? t('activity.kind.job')
                : t(`activity.history.kind.${run.kind}`))}
          </span>
          {below && (
            <span
              className={cn(
                'text-muted-foreground text-xs font-normal',
                // What was saved is the row's point, so more of it shows.
                run.kind === 'memory'
                  ? 'line-clamp-4 wrap-anywhere'
                  : 'line-clamp-1',
              )}
              title={below}
            >
              {below}
            </span>
          )}
        </TableCell>
        <TableCell className="text-muted-foreground">
          <span className="line-clamp-1" title={names || undefined}>
            {names || EMPTY_VALUE}
          </span>
        </TableCell>
        <TableCell>
          <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
            <Icon aria-hidden className="text-muted-foreground size-3.5" />
            {t(`activity.history.kind.${run.kind}`)}
          </span>
        </TableCell>
        <TableCell className="text-muted-foreground whitespace-nowrap">
          {trigger(run)}
        </TableCell>
        <TableCell>
          <span title={answer?.label ?? answer?.id ?? undefined}>
            <ScheduleStatusBadge
              className="max-w-40"
              status={run.status}
              context={{
                ...run,
                history: true,
                firstAnswer: isFirstAnswer(answer),
              }}
              label={answer?.label ?? answer?.id ?? undefined}
            />
          </span>
        </TableCell>
        <TableCell align="right" className="whitespace-nowrap tabular-nums">
          {formatDuration(run.duration_ms, intlLocale(i18n.language)) ||
            EMPTY_VALUE}
        </TableCell>
        <TableCell
          align="right"
          className="text-muted-foreground whitespace-nowrap tabular-nums"
        >
          {run.tokens ? formatCount(run.tokens) : EMPTY_VALUE}
        </TableCell>
      </TableRow>,
    );
  }

  return (
    <>
      <PageToolbar
        intro={t('activity.history.subtitle')}
        search={
          <SearchInput
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t('activity.history.search')}
          />
        }
        action={
          <div className="flex flex-wrap gap-2">
            <Select
              value={period}
              onValueChange={(value) =>
                setPeriod(value as (typeof PERIODS)[number])
              }
            >
              <SelectTrigger
                className="w-[170px]"
                size="field"
                shape="pill"
                aria-label={t('activity.history.periodFilter')}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {PERIODS.map((value) => (
                  <SelectItem key={value} value={value}>
                    {t('activity.history.period', {
                      count: Number(value),
                      formatted: formatCount(Number(value)),
                    })}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Select
              value={status}
              onValueChange={(value) =>
                setStatus(value as (typeof STATUS_FILTERS)[number])
              }
            >
              <SelectTrigger
                className="w-[160px]"
                size="field"
                shape="pill"
                aria-label={t('activity.history.statusFilter')}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {STATUS_FILTERS.map((value) => (
                  <SelectItem key={value} value={value}>
                    {t(`activity.history.statusFilters.${value}`)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        }
      />
      <div className="mb-4 overflow-x-auto">
        <ToggleGroup
          type="single"
          size="sm"
          value={kind}
          aria-label={t('activity.history.kindFilter')}
          onValueChange={(value) =>
            value && setKind(value as (typeof KIND_FILTERS)[number])
          }
        >
          {KIND_FILTERS.map((value) => (
            <ToggleGroupItem key={value} value={value}>
              {t(`activity.history.kindFilters.${value}`)}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
      </div>
      {runs === null ? (
        failed ? (
          <EmptyState
            tone="destructive"
            title={t('activity.history.loadError')}
            onRetry={() => void load(0)}
          />
        ) : (
          <LoadingState fill="block" />
        )
      ) : runs.length === 0 ? (
        <EmptyState
          title={
            query || kind !== 'all' || status !== 'all'
              ? t('activity.history.noMatches')
              : t('activity.history.empty')
          }
          description={t('activity.history.emptyHint')}
        />
      ) : (
        <>
          <TableContainer>
            <Table>
              <TableHead>
                <TableRow>
                  <TableHeader>
                    {t('activity.history.columns.when')}
                  </TableHeader>
                  <TableHeader minWidth="min-w-48">
                    {t('activity.history.columns.run')}
                  </TableHeader>
                  <TableHeader>
                    {t('activity.history.columns.owner')}
                  </TableHeader>
                  <TableHeader>
                    {t('activity.history.columns.kind')}
                  </TableHeader>
                  <TableHeader>
                    {t('activity.history.columns.trigger')}
                  </TableHeader>
                  <TableHeader>
                    {t('activity.history.columns.status')}
                  </TableHeader>
                  <TableHeader align="right">
                    {t('activity.history.columns.duration')}
                  </TableHeader>
                  <TableHeader align="right">
                    {t('activity.history.columns.tokens')}
                  </TableHeader>
                </TableRow>
              </TableHead>
              <TableBody>{rows}</TableBody>
            </Table>
          </TableContainer>
          <LoadMoreStatus
            loading={loading}
            error={failed}
            done={!hasMore}
            onRetry={() => void load(runs.length)}
          />
          {hasMore && !loading && !failed && (
            <div className="mt-2 flex justify-center">
              <Button
                type="button"
                variant="link"
                size="inline"
                onClick={() => void load(runs.length)}
              >
                {t('activity.history.loadMore')}
              </Button>
            </div>
          )}
          <p className="text-muted-foreground mt-3 text-xs">
            {t('activity.history.retention')}
          </p>
        </>
      )}
      <RunDetailDrawer run={activeRun} onClose={() => setActiveRun(null)} />
      {activeJob && (
        <JobResultPanel
          key={activeJob.id}
          run={activeJob}
          onClose={() => setActiveJob(null)}
        />
      )}
      <TraceSheet
        traceRef={trace?.ref ?? null}
        agentId={trace?.agentId}
        onClose={() => setTrace(null)}
      />
      <RequestPanel requestId={requestId} onClose={closeRequest} />
    </>
  );
}
