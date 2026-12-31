import { StatusTag } from '@/components/ui/status-mark';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import type { StatusLevel } from '@/components/ui/status-level';
import { EmptyState } from '@/components/ui/empty-state';
import { LoadingState } from '@/components/ui/loading-state';
import {
  PanelBody,
  PanelHeader,
  SidePanel,
} from '../../components/ui/side-panel';
import { selectToken } from '../../preferences/preferenceSlice';
import { formatDateTime } from '../../utils/dateTimeUtils';
import { Trace, TraceRef } from '../types';
import TraceChips from './TraceChips';
import TraceWaterfall from './TraceWaterfall';

type TraceSheetProps = {
  traceRef: TraceRef | null;
  agentId?: string;
  onClose: () => void;
};

function traceLevel(status: string): StatusLevel {
  switch (status) {
    case 'ok':
      return 'success';
    case 'error':
      return 'danger';
    case 'pending':
      return 'progress';
    case 'denied':
    case 'skipped':
    case 'cancelled':
      return 'neutral';
    case 'paused':
    default:
      return 'warning';
  }
}

/**
 * Side panel showing the execution trace(s) behind one Logs row. A chat turn
 * paused for tool approval has one trace per round, shown in order.
 */
export default function TraceSheet({
  traceRef,
  agentId,
  onClose,
}: TraceSheetProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [traces, setTraces] = useState<Trace[]>([]);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  // Bumped by Retry to re-run the fetch for the same trace.
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    if (!traceRef) return;
    const controller = new AbortController();
    setLoading(true);
    setFailed(false);
    setTraces([]);
    const params: Record<string, string> = {
      [traceRef.field]: traceRef.value,
    };
    if (agentId) params.api_key_id = agentId;
    userService
      .getTraces(params, token, controller.signal)
      .then(async (response: Response) => {
        if (!response.ok) throw new Error('Failed to load traces');
        const data = await response.json();
        setTraces(data.traces ?? []);
      })
      .catch((error: unknown) => {
        if ((error as Error)?.name === 'AbortError') return;
        console.error(error);
        setFailed(true);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [traceRef?.field, traceRef?.value, agentId, token, reloadKey]);

  return (
    <SidePanel
      open={traceRef !== null}
      onOpenChange={(open) => !open && onClose()}
      size="wide"
      aria-describedby={undefined}
    >
      <PanelHeader title={t('settings.logs.trace.title')} />
      <PanelBody>
        {loading && <LoadingState fill="block" />}
        {!loading && failed && (
          <EmptyState
            tone="destructive"
            size="sm"
            illustration="none"
            title={t('settings.logs.trace.failed')}
            onRetry={() => setReloadKey((key) => key + 1)}
          />
        )}
        {!loading && !failed && traces.length === 0 && (
          <EmptyState
            size="sm"
            illustration="none"
            title={t('settings.logs.trace.empty')}
          />
        )}
        {traces.map((trace, index) => (
          <section key={trace.id} className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2">
              {traces.length > 1 && (
                <span className="text-foreground text-sm font-medium">
                  {t('settings.logs.trace.round', { n: index + 1 })}
                </span>
              )}
              <span className="text-muted-foreground text-xs">
                {t(`settings.logs.trace.sources.${trace.source}`, trace.source)}
              </span>
              <span className="text-muted-foreground text-xs">
                {formatDateTime(trace.started_at)}
              </span>
              <StatusTag
                level={traceLevel(trace.status)}
                label={t(
                  `settings.logs.trace.status.${trace.status}`,
                  trace.status,
                )}
              />
            </div>
            <TraceChips
              durationMs={trace.duration_ms}
              counts={trace.summary ?? {}}
            />
            {trace.dropped_spans > 0 && (
              <p className="text-muted-foreground text-xs">
                {t('settings.logs.trace.droppedSpans', {
                  count: trace.dropped_spans,
                })}
              </p>
            )}
            <TraceWaterfall trace={trace} />
          </section>
        ))}
      </PanelBody>
    </SidePanel>
  );
}
