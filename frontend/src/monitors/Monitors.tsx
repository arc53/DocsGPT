import { StatusTag } from '@/components/ui/status-mark';
import { ACTIONS } from '@/components/ui/actions';
import { MessageSquare, Pause, Play } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { Link, useNavigate } from 'react-router-dom';

import PageToolbar from '@/components/PageToolbar';
import { Alert } from '@/components/ui/alert';
import { Card } from '@/components/ui/card';
import {
  DescriptionItem,
  DescriptionList,
} from '@/components/ui/description-list';
import { ActionMenu, type MenuOption } from '@/components/ui/dropdown-menu';
import { EmptyState } from '@/components/ui/empty-state';
import { LoadingState } from '@/components/ui/loading-state';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import ConfirmationModal from '@/modals/ConfirmationModal';
import { ActiveState } from '@/models/misc';
import { selectToken } from '@/preferences/preferenceSlice';
import type { AppDispatch } from '@/store';
import {
  EMPTY_VALUE,
  formatCount,
  formatDeadline,
  formatRelative,
} from '@/utils/dateTimeUtils';

import {
  actOnMonitor,
  loadMonitors,
  selectMonitors,
  selectMonitorsState,
} from './monitorsSlice';
import { liveSignedLink, SecretControls } from './SecretControls';
import { monitorStatus } from './monitorStatus';
import type { Monitor, MonitorStatus } from './types';

const LIVE: ReadonlySet<MonitorStatus> = new Set(['active', 'paused']);

/** Why a monitor ended (`paused_reason` on a finished one), as the server words it. */
const FINISH_REASON_KEYS: Record<string, string> = {
  decided: 'monitors.finished.decided',
  'used all its wakes': 'monitors.finished.usedAllWakes',
  expired: 'monitors.finished.expired',
  'cancelled by the user': 'monitors.finished.cancelledByUser',
  'cancelled from the chat': 'monitors.finished.cancelledFromChat',
  'its conversation can no longer be resumed':
    'monitors.finished.conversationGone',
};

/** Live monitors first, then finished ones; newest first within each. */
const ordered = (monitors: Monitor[]) => [
  ...monitors.filter((m) => LIVE.has(m.status)),
  ...monitors.filter((m) => !LIVE.has(m.status)),
];

/**
 * Settings → Monitors: what each monitor watches, how often, when it last
 * checked, how many wakes it has left and when it expires, with pause,
 * resume and cancel, and a live signed webhook link's Reveal secret (Set
 * signing secret for Stripe and Slack). Kept current by `monitor.updated`
 * events.
 */
export default function Monitors() {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  const monitors = ordered(useSelector(selectMonitors));
  const { loaded, loading, error } = useSelector(selectMonitorsState);
  const page = useRef<HTMLDivElement>(null);
  const [toCancel, setToCancel] = useState<Monitor | null>(null);
  const [cancelState, setCancelState] = useState<ActiveState>('INACTIVE');
  const [actionError, setActionError] = useState<string | null>(null);

  useEffect(() => {
    void dispatch(loadMonitors({ token }));
  }, [dispatch, token]);

  const act = async (monitor: Monitor, action: 'pause' | 'resume') => {
    setActionError(null);
    const result = await dispatch(
      actOnMonitor({ id: monitor.monitor_id, action, token }),
    );
    if (actOnMonitor.rejected.match(result)) {
      setActionError(t('monitors.actionError'));
    }
  };

  // Ending a signed webhook unmounts its secret controls, including the
  // original menu trigger. Find the replacement in the visible layout.
  const cancelFocus = () => {
    const rows = Array.from(
      page.current?.querySelectorAll<HTMLElement>('[data-cancel-target]') ?? [],
    );
    const row =
      rows.find((element) => element.getClientRects().length) ?? rows[0];
    return (
      row?.querySelector<HTMLElement>('button[aria-haspopup="menu"]') ?? row
    );
  };

  const cancel = async () => {
    if (!toCancel) return;
    const result = await dispatch(
      actOnMonitor({ id: toCancel.monitor_id, action: 'cancel', token }),
    );
    if (actOnMonitor.rejected.match(result)) {
      throw new Error(t('monitors.actionError'));
    }
  };

  const sourceLabel = (monitor: Monitor) =>
    t(`monitors.source.${monitor.source_type}`);

  const cadence = (monitor: Monitor) =>
    monitor.interval
      ? t('monitors.every', {
          interval: monitor.interval,
          interpolation: { escapeValue: false },
        })
      : t('monitors.onEvent');

  const lastChecked = (monitor: Monitor) =>
    formatRelative(monitor.last_checked_at) ?? EMPTY_VALUE;

  const wakes = (monitor: Monitor) =>
    `${formatCount(monitor.wakes_left)} / ${formatCount(monitor.max_wakes)}`;

  const expires = (monitor: Monitor) =>
    monitor.expires_at ? formatDeadline(monitor.expires_at) : EMPTY_VALUE;

  /** The paused or finished reason, as a status line; nothing for a running monitor. */
  const statusLine = (monitor: Monitor): string | null => {
    const { reasonKey } = monitorStatus(monitor.status, monitor.paused_kind);
    if (reasonKey) return t(reasonKey);
    const reason = monitor.paused_reason;
    if (!reason) return null;
    if (monitor.status === 'paused') {
      return t('monitors.pausedBecause', {
        reason,
        interpolation: { escapeValue: false },
      });
    }
    if (LIVE.has(monitor.status)) return null;
    const key = FINISH_REASON_KEYS[reason];
    return key
      ? t(key)
      : t('monitors.endedBecause', {
          reason,
          interpolation: { escapeValue: false },
        });
  };

  const menu = (
    monitor: Monitor,
    secretOptions: MenuOption[],
  ): MenuOption[] => {
    const options: MenuOption[] = [];
    if (monitor.conversation_id) {
      options.push({
        icon: MessageSquare,
        label: t('monitors.openConversation'),
        onClick: () => navigate(`/c/${monitor.conversation_id}`),
      });
    }
    options.push(...secretOptions);
    if (monitor.status === 'active') {
      options.push({
        icon: Pause,
        label: t('monitors.pause'),
        onClick: () => void act(monitor, 'pause'),
      });
    }
    if (monitor.status === 'paused') {
      options.push({
        icon: Play,
        label: t('monitors.resume'),
        onClick: () => void act(monitor, 'resume'),
      });
    }
    if (LIVE.has(monitor.status)) {
      options.push({
        icon: ACTIONS.cancelMonitor.icon,
        label: t('monitors.cancel'),
        variant: 'destructive',
        onClick: () => {
          setToCancel(monitor);
          setCancelState('ACTIVE');
        },
      });
    }
    return options;
  };

  const title = (monitor: Monitor, panel: React.ReactNode) => (
    <div className="flex min-w-0 flex-col gap-0.5">
      <p
        className="text-foreground truncate text-sm font-medium"
        title={monitor.description}
      >
        {monitor.conversation_id ? (
          <Link
            to={`/c/${monitor.conversation_id}`}
            className="hover:underline focus-visible:underline"
          >
            {monitor.description || t('monitors.untitled')}
          </Link>
        ) : (
          monitor.description || t('monitors.untitled')
        )}
      </p>
      <p className="text-muted-foreground truncate text-xs">
        {sourceLabel(monitor)}
        {liveSignedLink(monitor)?.has_secret && (
          <> · {t('monitors.linkCard.signingSecretSet')}</>
        )}
        {monitor.target ? (
          <>
            {' · '}
            <span className="font-mono" title={monitor.target}>
              {monitor.target}
            </span>
          </>
        ) : null}
      </p>
      {statusLine(monitor) && (
        <p
          className="text-muted-foreground text-xs wrap-break-word"
          data-testid="monitor-status-line"
        >
          {statusLine(monitor)}
        </p>
      )}
      {monitor.last_error && (
        <p
          className="text-muted-foreground text-xs wrap-break-word"
          title={monitor.last_error}
          data-testid="monitor-last-error"
        >
          {t('monitors.lastError', {
            error: monitor.last_error,
            interpolation: { escapeValue: false },
          })}
        </p>
      )}
      {panel}
    </div>
  );

  const actions = (monitor: Monitor, secretOptions: MenuOption[]) => {
    const options = menu(monitor, secretOptions);
    return options.length ? (
      <ActionMenu
        options={options}
        triggerLabel={t('monitors.menu', {
          name: monitor.description,
          interpolation: { escapeValue: false },
        })}
      />
    ) : null;
  };

  const row = (monitor: Monitor, layout: 'table' | 'card') => {
    const link = liveSignedLink(monitor);
    const cancelTarget =
      monitor.monitor_id === toCancel?.monitor_id
        ? { 'data-cancel-target': '', tabIndex: -1 }
        : {};
    return (
      <SecretControls
        key={monitor.monitor_id}
        monitorId={monitor.monitor_id}
        signature={link?.signature}
        hasSecret={link?.has_secret}
        exposed={link?.secret_exposed}
        place="settings"
      >
        {(options, panel) => {
          const heading = title(monitor, panel);
          const trigger = actions(monitor, options);
          const tag = (
            <StatusTag
              level={monitorStatus(monitor.status, monitor.paused_kind).level}
              label={t(`monitors.status.${monitor.status}`)}
            />
          );
          return layout === 'table' ? (
            <TableRow data-status={monitor.status} {...cancelTarget}>
              <TableCell className="max-w-[min(30vw,320px)]">
                {heading}
              </TableCell>
              <TableCell>{tag}</TableCell>
              <TableCell className="text-muted-foreground">
                {cadence(monitor)}
              </TableCell>
              <TableCell className="text-muted-foreground">
                {lastChecked(monitor)}
              </TableCell>
              <TableCell className="text-muted-foreground whitespace-nowrap tabular-nums">
                {wakes(monitor)}
              </TableCell>
              <TableCell className="text-muted-foreground">
                {expires(monitor)}
              </TableCell>
              <TableCell align="right">{trigger}</TableCell>
            </TableRow>
          ) : (
            <Card variant="filled" asChild>
              <li data-status={monitor.status} {...cancelTarget}>
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    {heading}
                    <div className="mt-1">{tag}</div>
                  </div>
                  {trigger}
                </div>
                <DescriptionList layout="justified" size="sm">
                  <DescriptionItem label={t('monitors.columns.interval')}>
                    {cadence(monitor)}
                  </DescriptionItem>
                  <DescriptionItem label={t('monitors.columns.lastChecked')}>
                    {lastChecked(monitor)}
                  </DescriptionItem>
                  <DescriptionItem label={t('monitors.columns.wakesLeft')}>
                    {wakes(monitor)}
                  </DescriptionItem>
                  <DescriptionItem label={t('monitors.columns.expires')}>
                    {expires(monitor)}
                  </DescriptionItem>
                </DescriptionList>
              </li>
            </Card>
          );
        }}
      </SecretControls>
    );
  };
  let body: React.ReactNode;
  if (loading && !loaded) {
    body = <LoadingState fill="block" />;
  } else if (error && !loaded) {
    body = (
      <EmptyState
        tone="destructive"
        illustration="none"
        title={t('monitors.loadError')}
        onRetry={() => void dispatch(loadMonitors({ token }))}
      />
    );
  } else if (monitors.length === 0) {
    body = (
      <EmptyState
        title={t('monitors.empty')}
        description={t('monitors.emptyHint')}
      />
    );
  } else {
    body = (
      <>
        <TableContainer className="hidden @min-[920px]:block">
          <Table>
            <TableHead>
              <TableRow>
                <TableHeader>{t('monitors.columns.monitor')}</TableHeader>
                <TableHeader>{t('monitors.columns.status')}</TableHeader>
                <TableHeader>{t('monitors.columns.interval')}</TableHeader>
                <TableHeader>{t('monitors.columns.lastChecked')}</TableHeader>
                <TableHeader>{t('monitors.columns.wakesLeft')}</TableHeader>
                <TableHeader>{t('monitors.columns.expires')}</TableHeader>
                <TableHeader align="right">
                  <span className="sr-only">
                    {t('monitors.columns.actions')}
                  </span>
                </TableHeader>
              </TableRow>
            </TableHead>
            <TableBody>
              {monitors.map((monitor) => row(monitor, 'table'))}
            </TableBody>
          </Table>
        </TableContainer>
        <ul className="flex flex-col gap-4 @min-[920px]:hidden">
          {monitors.map((monitor) => row(monitor, 'card'))}
        </ul>
      </>
    );
  }

  return (
    <div ref={page} className="@container flex min-w-0 flex-col">
      <PageToolbar intro={t('monitors.subtitle')} divider>
        {actionError && (
          <Alert variant="destructive" className="mb-6">
            {actionError}
          </Alert>
        )}
      </PageToolbar>
      {body}
      <ConfirmationModal
        message={t('monitors.cancelConfirm', {
          name: toCancel?.description ?? '',
          interpolation: { escapeValue: false },
        })}
        description={t('monitors.cancelConsequence')}
        modalState={cancelState}
        setModalState={setCancelState}
        focusFallback={cancelFocus}
        handleSubmit={cancel}
        submitLabel={t('monitors.cancel')}
        error={t('monitors.actionError')}
        variant="destructive"
      />
    </div>
  );
}
