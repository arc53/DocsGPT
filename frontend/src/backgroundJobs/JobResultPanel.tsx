import { ArrowRight } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { Link } from 'react-router-dom';

import { ArtifactCard } from '@/components/ArtifactCard';
import ArtifactPanel from '@/components/ArtifactPanel';
import { Button } from '@/components/ui/button';
import { CodeBlock } from '@/components/ui/code-block';
import { EmptyState } from '@/components/ui/empty-state';
import { LoadingState } from '@/components/ui/loading-state';
import {
  PanelBody,
  PanelFooter,
  PanelHeader,
  SidePanel,
} from '@/components/ui/side-panel';

import type { HistoryRun } from '../activity/historyTypes';
import { ApiError } from '../api/services/apiError';
import backgroundService, {
  type BackgroundJobResult,
} from '../api/services/backgroundService';
import {
  cardsFromToolCalls,
  type ArtifactCardItem,
} from '../conversation/artifactCards';
import { selectToken } from '../preferences/preferenceSlice';
import JobStatus from './JobStatus';

/** Read a finished job in Activity without entering its chat or taking its queued follow-up. */
export default function JobResultPanel({
  run,
  onClose,
}: {
  run: HistoryRun;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [job, setJob] = useState<
    BackgroundJobResult | 'missing' | 'failed' | null
  >(null);
  const [attempt, setAttempt] = useState(0);
  const [file, setFile] = useState<ArtifactCardItem | null>(null);

  useEffect(() => {
    let current = true;
    setJob(null);
    backgroundService.getJobResult(run.id, token).then(
      (result) => current && setJob(result),
      (error: unknown) => {
        if (!current) return;
        setJob(
          error instanceof ApiError && error.status === 404
            ? 'missing'
            : 'failed',
        );
      },
    );
    return () => {
      current = false;
    };
  }, [run.id, token, attempt]);

  const result = typeof job === 'string' ? null : job;
  const files = cardsFromToolCalls(undefined, result?.artifacts);

  return (
    <SidePanel
      open
      onOpenChange={(open) => !open && onClose()}
      aria-describedby={undefined}
    >
      {file && result ? (
        <ArtifactPanel
          artifactId={file.id}
          toolName={file.toolName}
          conversationId={result.conversation_id ?? null}
          onBack={() => setFile(null)}
          backLabel={t('backgroundJobs.result.back')}
        />
      ) : (
        <>
          <PanelHeader
            title={t('backgroundJobs.result.title')}
            description={[run.title, run.conversation_name]
              .filter(Boolean)
              .join(' · ')}
            metadata={result && <JobStatus status={result.status} />}
          />
          <PanelBody>
            {job === 'missing' ? (
              <EmptyState
                size="sm"
                illustration="none"
                title={t('backgroundJobs.result.notFound')}
              />
            ) : job === 'failed' ? (
              <EmptyState
                size="sm"
                illustration="none"
                tone="destructive"
                title={t('backgroundJobs.result.loadError')}
                onRetry={() => setAttempt((n) => n + 1)}
              />
            ) : !job ? (
              <LoadingState />
            ) : (
              <>
                {files.map((item) => (
                  <ArtifactCard key={item.id} item={item} onOpen={setFile} />
                ))}
                {job.error && (
                  <CodeBlock tone="destructive">{job.error}</CodeBlock>
                )}
                {job.result && (
                  <CodeBlock wrap="anywhere">{job.result}</CodeBlock>
                )}
                {!files.length && !job.result && !job.error && (
                  <p className="text-muted-foreground text-sm">
                    {t('backgroundJobs.result.empty')}
                  </p>
                )}
              </>
            )}
          </PanelBody>
          {result?.conversation_id && (
            <PanelFooter className="justify-start">
              <Button variant="link" size="inline" asChild>
                <Link to={`/c/${result.conversation_id}`}>
                  {t('activity.schedules.openChat')}
                  <ArrowRight aria-hidden />
                </Link>
              </Button>
            </PanelFooter>
          )}
        </>
      )}
    </SidePanel>
  );
}
