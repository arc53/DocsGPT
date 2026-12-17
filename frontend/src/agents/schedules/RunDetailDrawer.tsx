import { scheduleStatusLevel } from '@/agents/schedules/scheduleStatusLevel';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { ArrowRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import { Button } from '@/components/ui/button';
import { CodeBlock } from '@/components/ui/code-block';
import {
  DescriptionItem,
  DescriptionList,
} from '@/components/ui/description-list';
import { SectionHeader } from '@/components/ui/section-header';
import { PanelBody, PanelHeader, SidePanel } from '@/components/ui/side-panel';
import { formatTimestamp } from '../../utils/dateTimeUtils';
import type { ScheduleRun } from '../types/schedule';
import { isPauseSkip, runReason } from './runReason';
import ScheduleStatusBadge from './StatusBadge';

export type RunDetailDrawerProps = {
  run: ScheduleRun | null;
  onClose: () => void;
};

/** Side sheet with a single run's output / error (terminal-state only). */
export default function RunDetailDrawer({
  run,
  onClose,
}: RunDetailDrawerProps) {
  const { t } = useTranslation();
  if (!run) return null;
  const reason = runReason(run);
  // A run skipped while paused for its payer: a reason, not an error.
  const pauseSkip = isPauseSkip(run);
  const { level } = scheduleStatusLevel(run.status, run);
  const skipped = run.status === 'skipped';

  return (
    <SidePanel
      open
      onOpenChange={(open) => !open && onClose()}
      aria-describedby={undefined}
    >
      <PanelHeader title={t('agents.schedules.runDetails.title')} />
      <PanelBody>
        <DescriptionList size="sm">
          <DescriptionItem label={t('agents.schedules.runDetails.status')}>
            <ScheduleStatusBadge status={run.status} context={run} />
          </DescriptionItem>
          <DescriptionItem
            label={t('agents.schedules.runDetails.scheduledFor')}
          >
            {formatTimestamp(run.scheduled_for)}
          </DescriptionItem>
          <DescriptionItem label={t('agents.schedules.runDetails.started')}>
            {formatTimestamp(run.started_at)}
          </DescriptionItem>
          <DescriptionItem label={t('agents.schedules.runDetails.finished')}>
            {formatTimestamp(run.finished_at)}
          </DescriptionItem>
          <DescriptionItem label={t('agents.schedules.runDetails.tokens')}>
            {t('agents.schedules.runDetails.tokensValue', {
              prompt: run.prompt_tokens,
              generated: run.generated_tokens,
            })}
          </DescriptionItem>
          <DescriptionItem label={t('agents.schedules.runDetails.trigger')}>
            {t(`agents.schedules.trigger.${run.trigger_source}`, {
              defaultValue: run.trigger_source,
            })}
          </DescriptionItem>
        </DescriptionList>
        {run.conversation_id && (
          <Button variant="link" size="inline" className="self-start" asChild>
            <Link to={`/c/${run.conversation_id}`} onClick={onClose}>
              {t('agents.schedules.runDetails.openConversation')}
              <ArrowRight aria-hidden className="size-3" />
            </Link>
          </Button>
        )}
        {level === 'neutral' && run.error && (
          <p className="text-sm wrap-break-word">{run.error}</p>
        )}
        {(level === 'danger' || level === 'warning') && (
          <section className="flex flex-col gap-1">
            <Alert variant={level === 'warning' ? 'warning' : 'destructive'}>
              <AlertDescription>
                {reason
                  ? t(
                      skipped
                        ? 'agents.schedules.runDetails.skippedWithType'
                        : 'agents.schedules.runDetails.errorWithType',
                      {
                        // A label with an apostrophe; React escapes on render.
                        interpolation: { escapeValue: false },
                        type: t(`activity.now.errorType.${reason}`, {
                          defaultValue: reason,
                        }),
                      },
                    )
                  : t(
                      skipped
                        ? 'agents.schedules.status.skipped'
                        : 'agents.schedules.runDetails.error',
                    )}
              </AlertDescription>
            </Alert>
            {/* A pause has no text beyond its reason. */}
            {run.error && (!pauseSkip || run.error !== reason) && (
              <CodeBlock maxHeight="sm">{run.error}</CodeBlock>
            )}
          </section>
        )}
        {run.output && (
          <section className="flex min-h-0 flex-1 flex-col gap-1">
            <SectionHeader
              as="h3"
              size="xs"
              title={
                <>
                  {t('agents.schedules.runDetails.output')}
                  {run.output_truncated && (
                    <span className="text-muted-foreground ml-1 text-xs">
                      {t('agents.schedules.runDetails.truncated')}
                    </span>
                  )}
                </>
              }
            />
            <CodeBlock maxHeight="parent" className="min-h-0 flex-1">
              {run.output}
            </CodeBlock>
          </section>
        )}
      </PanelBody>
    </SidePanel>
  );
}
