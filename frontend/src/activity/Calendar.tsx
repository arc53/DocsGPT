import { ChevronLeft, ChevronRight } from 'lucide-react';
import { useLayoutEffect, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import PageToolbar from '@/components/PageToolbar';
import { Button } from '@/components/ui/button';
import { EmptyState } from '@/components/ui/empty-state';
import { IconButton } from '@/components/ui/icon-button';
import { LoadingState } from '@/components/ui/loading-state';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ToggleChip } from '@/components/ui/toggle-chip';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { cn } from '@/lib/utils';

import RunDetailDrawer from '../agents/schedules/RunDetailDrawer';
import { runScheduleNow } from '../agents/schedules/schedulesSlice';
import type { ScheduleRun } from '../agents/types/schedule';
import activityService from '../api/services/activityService';
import schedulesService from '../api/services/schedulesService';
import { useMediaQuery } from '../hooks';
import { selectToken } from '../preferences/preferenceSlice';
import { selectMonitorStatusKey } from '../monitors/monitorsSlice';
import { showActionToast } from '../notifications/actionToastSlice';
import type { AppDispatch } from '../store';
import { headingLocale } from '../utils/dateTimeUtils';
import { selectActivityRevision } from './activitySlice';
import { agentOptions } from './calendar/agentFilter';
import AgendaList from './calendar/AgendaList';
import { addDays, stepAnchor, viewWindow } from './calendar/dates';
import EventPanel from './calendar/EventPanel';
import type { FrequentBlock } from './calendar/layout';
import { STATE_CLASS, SYNC_CLASS } from './calendar/layout';
import MonthGrid from './calendar/MonthGrid';
import { nextRefreshAt } from './calendar/refresh';
import type {
  CalendarEvent,
  CalendarView,
  MonitorRange,
  PlannedWindow,
  ScheduleEvent,
} from './calendar/types';
import WeekGrid from './calendar/WeekGrid';
import { ACTIVITY_MONITORS_PATH } from './paths';

/** The agent filter's values besides an agent id. */
const ALL = 'all';
const CHAT = 'chat';
/** The longest timer the calendar sets before checking again. */
const MAX_REFRESH_WAIT_MS = 60 * 60_000;

const LEGEND = [
  ['planned', 'planned'],
  ['running', 'running'],
  ['success', 'success'],
  ['failed', 'failed'],
  ['missed', 'missed'],
  ['paused', 'paused'],
] as const;

/**
 * Activity › Calendar: planned runs (expanded from each schedule's cron),
 * past runs by status, knowledge syncs at their times and monitors as
 * ranges, as a day, week, month or agenda. A slot opens its schedule, a past
 * run its details and a sync its sources.
 */
export default function Calendar() {
  const { t, i18n } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  // Refetch when activity may have changed: an event, or a poll with news.
  const revision = useSelector(selectActivityRevision);
  const monitorKey = useSelector(selectMonitorStatusKey);
  const { isMobile } = useMediaQuery();

  const [view, setView] = useState<CalendarView>(isMobile ? 'agenda' : 'week');
  const [anchor, setAnchor] = useState(() => new Date());
  const [agent, setAgent] = useState<string>(ALL);
  // The chosen agent's name, to keep it listed in windows it has no slot in.
  const [chosenAgent, setChosenAgent] = useState<{
    id: string;
    name: string;
  } | null>(null);
  const [showMonitors, setShowMonitors] = useState(true);
  const [showSyncs, setShowSyncs] = useState(true);
  const [hidePast, setHidePast] = useState(false);
  // The last window loaded, and the window whose load failed: data for
  // another window is not shown (a new week loads, then fails, on its own).
  const [loaded, setLoaded] = useState<{
    key: string;
    data: PlannedWindow;
  } | null>(null);
  const [failedKey, setFailedKey] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [selection, setSelection] = useState<
    | { kind: 'event'; event: CalendarEvent }
    | { kind: 'block'; block: FrequentBlock }
    | null
  >(null);
  const [activeRun, setActiveRun] = useState<ScheduleRun | null>(null);
  const [now, setNow] = useState(() => Date.now());

  // A phone has no room for a time grid: it shows the agenda or the month.
  // The media query settles after the first render, so follow it.
  useEffect(() => {
    if (isMobile && (view === 'day' || view === 'week')) setView('agenda');
  }, [isMobile, view]);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  const { start, end, days } = useMemo(
    () => viewWindow(view, anchor),
    [view, anchor],
  );

  // Watching comes with the window, and the Now snapshot has no monitors:
  // reload when one is created, paused, resumed, cancelled or ends (the
  // monitors store hears monitor.updated). The list's first load isn't news.
  const seenMonitors = useRef(monitorKey);
  useEffect(() => {
    const previous = seenMonitors.current;
    seenMonitors.current = monitorKey;
    if (previous !== null && monitorKey !== previous) setReload((n) => n + 1);
  }, [monitorKey]);

  const windowKey = `${start.toISOString()}|${end.toISOString()}`;
  const data = loaded?.key === windowKey ? loaded.data : null;
  const failed = failedKey === windowKey;

  useEffect(() => {
    let cancelled = false;
    setFailedKey(null);
    activityService
      .planned(start, end, token)
      .then((next) => {
        if (!cancelled) setLoaded({ key: windowKey, data: next });
      })
      .catch(() => {
        if (!cancelled) setFailedKey(windowKey);
      });
    return () => {
      cancelled = true;
    };
  }, [start, end, token, revision, reload]);

  // A slot whose run never shows up turns missed on the server's clock, and
  // no event or snapshot says so: reload when the first one is due. Capped,
  // as a timer can't wait out a 62-day window. A failed reload keeps the
  // last data on screen, so it sets the timer again too.
  useEffect(() => {
    if (!data) return;
    const due = nextRefreshAt(data.events, Date.now());
    if (due === null) return;
    const timer = window.setTimeout(
      () => setReload((n) => n + 1),
      Math.min(due - Date.now(), MAX_REFRESH_WAIT_MS),
    );
    return () => window.clearTimeout(timer);
  }, [data, failedKey]);

  // Agents that have a slot in the window, and the chosen one, for the filter.
  const agents = useMemo(
    () =>
      agentOptions(
        data?.events ?? [],
        agent === ALL ? null : agent === CHAT ? 'chat' : chosenAgent,
      ),
    [data, agent, chosenAgent],
  );
  const chooseAgent = (id: string) => {
    setAgent(id);
    const name = agents.list.find(([option]) => option === id)?.[1];
    setChosenAgent(name === undefined ? null : { id, name });
  };

  const events = useMemo(
    () =>
      (data?.events ?? []).filter((event) => {
        // A day summary is past only once its last slot is.
        if (hidePast && Date.parse(event.until ?? event.at) < now) return false;
        // Syncs belong to no agent: their chip shows or hides them.
        if (event.kind === 'sync') return showSyncs;
        if (agent === CHAT && event.agent_id) return false;
        if (agent !== ALL && agent !== CHAT && event.agent_id !== agent)
          return false;
        return true;
      }),
    [data, agent, hidePast, showSyncs, now],
  );
  const monitors = showMonitors ? (data?.monitors ?? []) : [];

  const locale = headingLocale(i18n.language);
  const rangeLabel = (() => {
    if (view === 'day') {
      return new Intl.DateTimeFormat(locale, {
        weekday: 'long',
        day: 'numeric',
        month: 'long',
        year: 'numeric',
      }).format(start);
    }
    if (view === 'month') {
      return new Intl.DateTimeFormat(locale, {
        month: 'long',
        year: 'numeric',
      }).format(anchor);
    }
    const format = new Intl.DateTimeFormat(locale, {
      day: 'numeric',
      month: 'long',
      year: 'numeric',
    });
    return format.formatRange(start, addDays(end, -1));
  })();

  const openEvent = async (event: CalendarEvent) => {
    if (event.kind === 'schedule' && event.run_id) {
      try {
        const { run } = await schedulesService.getRun(
          event.schedule_id,
          event.run_id,
          token,
        );
        setActiveRun(run);
      } catch {
        dispatch(
          showActionToast({
            variant: 'destructive',
            message: t('activity.calendar.runLoadError'),
          }),
        );
      }
      return;
    }
    setSelection({ kind: 'event', event });
  };

  const openMonitor = (monitor: MonitorRange) =>
    navigate(
      monitor.conversation_id
        ? `/c/${monitor.conversation_id}`
        : ACTIVITY_MONITORS_PATH,
    );

  const toolbar = useRef<HTMLDivElement>(null);
  const track = useRef<HTMLDivElement>(null);
  const [compact, setCompact] = useState(false);
  useLayoutEffect(() => {
    const bar = toolbar.current;
    const full = track.current;
    if (!bar || !full || typeof ResizeObserver === 'undefined') return;
    const dates = bar.firstElementChild as HTMLElement;
    const agent = full.previousElementSibling as HTMLElement;
    const measure = () => {
      // Compare natural widths even while the range is truncated or the
      // full track is hidden. Its own width never depends on the picker.
      const dateWidth =
        Array.from(dates.children).reduce(
          (width, node) => width + node.scrollWidth,
          0,
        ) + 28;
      setCompact(
        bar.clientWidth < 640 ||
          dateWidth + agent.offsetWidth + full.scrollWidth + 20 >
            bar.clientWidth,
      );
    };
    measure();
    const observer = new ResizeObserver(measure);
    [bar, full, agent, ...dates.children].forEach((node) =>
      observer.observe(node),
    );
    return () => observer.disconnect();
  }, [rangeLabel, isMobile]);

  const views: CalendarView[] = isMobile
    ? ['month', 'agenda']
    : ['day', 'week', 'month', 'agenda'];

  const body = !data ? (
    failed ? (
      <EmptyState
        tone="destructive"
        illustration="none"
        title={t('activity.calendar.loadError')}
        onRetry={() => setReload((n) => n + 1)}
      />
    ) : (
      <LoadingState fill="block" />
    )
  ) : view === 'month' ? (
    <MonthGrid
      days={days}
      month={anchor.getMonth()}
      events={events}
      now={now}
      onSelectEvent={(event) => void openEvent(event)}
      onSelectBlock={(block) => setSelection({ kind: 'block', block })}
      onOpenDay={(day) => {
        setAnchor(day);
        setView(isMobile ? 'agenda' : 'day');
      }}
      monitors={monitors}
      onSelectMonitor={openMonitor}
    />
  ) : view === 'agenda' ? (
    <AgendaList
      days={days}
      events={events}
      monitors={monitors}
      now={now}
      onSelectEvent={(event) => void openEvent(event)}
      onSelectBlock={(block) => setSelection({ kind: 'block', block })}
      onSelectMonitor={openMonitor}
    />
  ) : (
    <WeekGrid
      days={days}
      events={events}
      monitors={monitors}
      now={now}
      onSelectEvent={(event) => void openEvent(event)}
      onSelectBlock={(block) => setSelection({ kind: 'block', block })}
      onSelectMonitor={openMonitor}
    />
  );

  return (
    <>
      <PageToolbar intro={t('activity.calendar.subtitle')} />
      <div className="@container">
        <div
          ref={toolbar}
          className="relative mb-4 flex min-w-0 flex-col gap-3 @[40rem]:flex-row @[40rem]:items-center"
        >
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <Button
              place="chrome"
              type="button"
              variant="outline"
              onClick={() => setAnchor(new Date())}
            >
              {t('activity.calendar.todayButton')}
            </Button>
            <IconButton
              place="chrome"
              side="bottom"
              label={t('activity.calendar.previous')}
              variant="ghost-muted"
              onClick={() => setAnchor((a) => stepAnchor(view, a, -1))}
            >
              <ChevronLeft aria-hidden />
            </IconButton>
            <IconButton
              place="chrome"
              side="bottom"
              label={t('activity.calendar.next')}
              variant="ghost-muted"
              onClick={() => setAnchor((a) => stepAnchor(view, a, 1))}
            >
              <ChevronRight aria-hidden />
            </IconButton>
            <h2 className="text-foreground ms-1 truncate text-lg font-semibold">
              {rangeLabel}
            </h2>
          </div>
          <div className="flex min-w-0 items-center gap-2">
            <Select value={agent} onValueChange={chooseAgent}>
              <SelectTrigger
                className="min-w-0 flex-1 @[40rem]:w-[180px] @[40rem]:flex-none"
                size="field"
                shape="pill"
                aria-label={t('activity.calendar.agentFilter')}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL}>
                  {t('activity.calendar.allAgents')}
                </SelectItem>
                {agents.list.map(([id, name]) => (
                  <SelectItem key={id} value={id}>
                    {name || t('agents.pageHeader.fallbackName')}
                  </SelectItem>
                ))}
                {agents.chat && (
                  <SelectItem value={CHAT}>
                    {t('activity.schedules.createdInChat')}
                  </SelectItem>
                )}
              </SelectContent>
            </Select>
            <div
              ref={track}
              inert={compact}
              aria-hidden={compact}
              className={
                compact
                  ? 'invisible absolute top-0 left-0 h-0 w-max max-w-full overflow-hidden'
                  : 'flex w-max'
              }
            >
              <ToggleGroup
                type="single"
                size="sm"
                value={view}
                aria-label={t('activity.calendar.viewLabel')}
                onValueChange={(next) => next && setView(next as CalendarView)}
              >
                {views.map((value) => (
                  <ToggleGroupItem key={value} value={value}>
                    {t(`activity.calendar.views.${value}`)}
                  </ToggleGroupItem>
                ))}
              </ToggleGroup>
            </div>
            {compact && (
              <Select
                value={view}
                onValueChange={(next) => setView(next as CalendarView)}
              >
                <SelectTrigger
                  size="field"
                  shape="pill"
                  aria-label={t('activity.calendar.viewLabel')}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {views.map((value) => (
                    <SelectItem key={value} value={value}>
                      {t(`activity.calendar.views.${value}`)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
          </div>
        </div>
        <div className="mb-4 flex flex-wrap items-center gap-2">
          <ToggleChip pressed={showMonitors} onPressedChange={setShowMonitors}>
            {t('activity.calendar.monitors')}
          </ToggleChip>
          <ToggleChip pressed={showSyncs} onPressedChange={setShowSyncs}>
            {t('activity.calendar.knowledgeSyncs')}
          </ToggleChip>
          <ToggleChip pressed={hidePast} onPressedChange={setHidePast}>
            {t('activity.calendar.hidePast')}
          </ToggleChip>
          <ul className="text-muted-foreground ms-auto hidden flex-wrap items-center gap-x-3 gap-y-1 text-xs @[48rem]:flex">
            {LEGEND.map(([key, state]) => (
              <li key={key} className="inline-flex items-center gap-1.5">
                <span
                  aria-hidden
                  className={cn('h-3 w-4 rounded-sm', STATE_CLASS[state])}
                />
                {t(`activity.calendar.legend.${key}`)}
              </li>
            ))}
            <li className="inline-flex items-center gap-1.5">
              <span
                aria-hidden
                className={cn('h-3 w-4 rounded-sm', SYNC_CLASS)}
              />
              {t('activity.calendar.legend.sync')}
            </li>
          </ul>
        </div>
      </div>
      {data && data.truncated.length > 0 && (
        <p className="text-muted-foreground mb-3 text-xs">
          {t('activity.calendar.truncated')}
        </p>
      )}
      {body}
      <EventPanel
        // One panel per schedule: closing it or opening another schedule
        // starts its Run now afresh, and a late result can't land elsewhere.
        key={
          selection
            ? selection.kind === 'event'
              ? selection.event.schedule_id
              : selection.block.schedule_id
            : 'closed'
        }
        selection={selection}
        onClose={() => setSelection(null)}
        onRunNow={async (scheduleId) => {
          await dispatch(runScheduleNow({ id: scheduleId, token })).unwrap();
          setReload((n) => n + 1);
        }}
        onOpenRun={(event: ScheduleEvent) => {
          setSelection(null);
          void openEvent(event);
        }}
      />
      <RunDetailDrawer run={activeRun} onClose={() => setActiveRun(null)} />
    </>
  );
}
