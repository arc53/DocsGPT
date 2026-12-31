import { useTranslation } from 'react-i18next';

import devicesService, { AuditEntry } from '../api/services/devicesService';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { Card } from '../components/ui/card';
import { EmptyState } from '../components/ui/empty-state';
import { ListRow, ListRows } from '../components/ui/list-row';
import { LoadingState } from '../components/ui/loading-state';
import { LoadMoreStatus } from '../components/ui/load-more-status';
import { MetaLine } from '../components/ui/meta-line';
import { useLoadMore } from '../hooks/useLoadMore';
import {
  EMPTY_VALUE,
  formatCount,
  formatTimestamp,
} from '../utils/dateTimeUtils';

/** Commands per request; older ones load as the list's end scrolls into view. */
const AUDIT_PAGE_SIZE = 50;

type DeviceAuditListProps = {
  deviceId: string;
  token: string | null;
};

/**
 * A paired device's command history, newest first. It mounts when the
 * "Recent activity" disclosure opens (so the first fetch stays lazy), and
 * scrolls inside a capped inner box so the page keeps its length.
 */
export default function DeviceAuditList({
  deviceId,
  token,
}: DeviceAuditListProps) {
  const { t } = useTranslation();
  const feed = useLoadMore<AuditEntry, number>({
    getKey: (entry) => String(entry.id),
    resetKey: deviceId,
    load: async (offset) => {
      const from = offset ?? 0;
      const res = await devicesService.listAudit(
        deviceId,
        token,
        AUDIT_PAGE_SIZE,
        from,
      );
      const entries = res.entries || [];
      return {
        items: entries,
        next: entries.length < AUDIT_PAGE_SIZE ? null : from + entries.length,
      };
    },
  });
  const entries = feed.items;

  if (entries.length === 0) {
    if (feed.loading) {
      return (
        <LoadingState
          fill="block"
          size="sm"
          label={t('settings.devices.auditLoading')}
        />
      );
    }
    if (feed.error) {
      return (
        <Alert variant="destructive">
          <AlertDescription>
            <p>
              {t('settings.devices.auditError')}{' '}
              <AlertAction onClick={feed.retry}>
                {t('errorBoundary.tryAgain')}
              </AlertAction>
            </p>
          </AlertDescription>
        </Alert>
      );
    }
    return (
      <EmptyState
        size="sm"
        illustration="none"
        title={t('settings.devices.auditEmpty')}
      />
    );
  }

  return (
    <>
      <Card variant="subtle" padding="none" className="overflow-hidden">
        <div
          className="scrollbar-overlay max-h-[45svh] overflow-y-auto"
          role="region"
          aria-label={t('settings.devices.auditCommands')}
          tabIndex={0}
        >
          <ListRows>
            {entries.map((entry) => (
              <ListRow
                key={entry.id}
                wrap
                title={
                  <code className="font-mono text-xs whitespace-pre-wrap">
                    {entry.command || EMPTY_VALUE}
                  </code>
                }
                description={
                  <>
                    <MetaLine>
                      {/* Dispatch alone says nothing about whether the command was approved. */}
                      {(entry.error === 'denied' ||
                        entry.decision === 'denied') && (
                        <span>{t('activity.history.status.denied')}</span>
                      )}
                      <span>
                        {t('settings.devices.auditExit', {
                          value: entry.exit_code ?? EMPTY_VALUE,
                        })}
                      </span>
                      <span>
                        <span
                          className={
                            entry.duration_ms == null ? undefined : 'sr-only'
                          }
                        >
                          {t('settings.devices.auditDuration')}{' '}
                        </span>
                        {entry.duration_ms == null
                          ? EMPTY_VALUE
                          : t('settings.devices.auditDurationValue', {
                              value: formatCount(entry.duration_ms),
                            })}
                      </span>
                    </MetaLine>
                    {entry.created_at ? (
                      <time dateTime={entry.created_at}>
                        {formatTimestamp(entry.created_at)}
                      </time>
                    ) : (
                      EMPTY_VALUE
                    )}
                  </>
                }
              />
            ))}
          </ListRows>
          <div ref={feed.sentinelRef} aria-hidden="true" className="h-px" />
        </div>
      </Card>
      {entries.length >= AUDIT_PAGE_SIZE ? (
        <LoadMoreStatus
          loading={feed.loading}
          error={feed.error}
          done={feed.done}
          onRetry={feed.retry}
        />
      ) : null}
    </>
  );
}
