import { ChevronDown, X } from 'lucide-react';
import { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import { cn } from '@/lib/utils';
import { ocrLanguageMessage } from '@/utils/ocrLanguageWarning';

import DuplicateSourceActions from '../upload/DuplicateSourceActions';
import {
  dismissUploadTask,
  ingestWarningMessage,
  selectUploadTasks,
  type UploadTask,
} from '../upload/uploadSlice';
import { IconButton } from '@/components/ui/icon-button';
import { Collapsible } from './ui/collapsible';
import {
  Toast,
  ToastActions,
  ToastContent,
  ToastHeader,
  ToastItem,
  ToastMessage,
  ToastStatus,
  ToastTitle,
} from './ui/toast';

const PROGRESS_RADIUS = 10;
const PROGRESS_CIRCUMFERENCE = 2 * Math.PI * PROGRESS_RADIUS;

const IN_PROGRESS_STATUSES = new Set<UploadTask['status']>([
  'preparing',
  'uploading',
  'training',
]);

/**
 * Single merged upload card — Google-Drive style. Multiple in-flight
 * uploads share one toast with a list of rows; the header reflects
 * the *primary* task's status (the newest still-running task, or the
 * newest task overall if all are terminal). Per-task progress lives
 * on each row.
 *
 * Renders only its ``Toast`` card: App.tsx mounts the shared
 * ``ToastViewport`` and places this card at the bottom of the stack
 * (and moves the whole stack left while the workflow Preview drawer is
 * open).
 *
 * Dismissal: the header X dismisses every visible task at once
 * (mirrors the GDrive panel close — keeps the surface tidy without
 * per-row controls). The chevron collapses the row list.
 */
export default function UploadToast() {
  const [collapsed, setCollapsed] = useState(false);
  const rowsId = useId();

  const { t } = useTranslation();
  const dispatch = useDispatch();
  const uploadTasks = useSelector(selectUploadTasks);

  const visibleTasks = uploadTasks.filter((task) => !task.dismissed);
  if (visibleTasks.length === 0) return null;

  // Pick the task that drives the header status: prefer a still-
  // running task (most-recent first since the slice unshifts), and
  // fall back to whatever's most-recent if everything is terminal.
  const primaryTask =
    visibleTasks.find((task) => IN_PROGRESS_STATUSES.has(task.status)) ??
    visibleTasks[0];

  const headerLabel = getStatusHeading(primaryTask.status, t);

  const dismissAll = () => {
    for (const task of visibleTasks) {
      dispatch(dismissUploadTask(task.id));
    }
  };

  return (
    <Toast>
      <ToastHeader
        variant={primaryTask.status === 'failed' ? 'destructive' : 'default'}
      >
        <ToastTitle>{headerLabel}</ToastTitle>
        <ToastActions>
          <IconButton
            place="row"
            variant="ghost-muted"
            onClick={() => setCollapsed((prev) => !prev)}
            aria-expanded={!collapsed}
            aria-controls={rowsId}
            label={
              collapsed
                ? t('modals.uploadDoc.progress.expandDetails')
                : t('modals.uploadDoc.progress.collapseDetails')
            }
          >
            <ChevronDown
              className={cn(
                'transition-transform duration-200',
                collapsed && 'rotate-180',
              )}
            />
          </IconButton>
          <IconButton
            place="row"
            variant="ghost-muted"
            onClick={dismissAll}
            label={t('modals.uploadDoc.progress.dismiss')}
            icon={X}
          />
        </ToastActions>
      </ToastHeader>

      <Collapsible open={!collapsed} id={rowsId}>
        <ToastContent scrollable>
          {visibleTasks.map((task) => (
            <UploadRow key={task.id} task={task} t={t} />
          ))}
        </ToastContent>
      </Collapsible>
    </Toast>
  );
}

function UploadRow({
  task,
  t,
}: {
  task: UploadTask;
  t: ReturnType<typeof useTranslation>['t'];
}) {
  const dispatch = useDispatch();
  const showProgress = IN_PROGRESS_STATUSES.has(task.status);
  const warning = task.status === 'completed' && ingestWarningMessage(t, task);
  const rawProgress = Math.min(Math.max(task.progress ?? 0, 0), 100);
  const formattedProgress = Math.round(rawProgress);
  const progressOffset = PROGRESS_CIRCUMFERENCE * (1 - rawProgress / 100);

  return (
    <>
      <ToastItem
        label={<span title={task.fileName}>{task.fileName}</span>}
        meta={
          task.status === 'training' && task.stage
            ? t(`modals.uploadDoc.progress.${task.stage}`)
            : undefined
        }
      >
        {showProgress && (
          // Determinate ring: ToastStatus "pending" is an indeterminate
          // spinner, and each row reports its own percentage.
          <svg
            width="24"
            height="24"
            viewBox="0 0 24 24"
            className="text-primary size-6 shrink-0"
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={formattedProgress}
            aria-label={t('modals.uploadDoc.progress.uploadProgress', {
              progress: formattedProgress,
            })}
          >
            <circle
              className="text-muted dark:text-muted-foreground/30"
              stroke="currentColor"
              strokeWidth="2"
              cx="12"
              cy="12"
              r={PROGRESS_RADIUS}
              fill="none"
            />
            <circle
              className="text-primary"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeDasharray={PROGRESS_CIRCUMFERENCE}
              strokeDashoffset={progressOffset}
              cx="12"
              cy="12"
              r={PROGRESS_RADIUS}
              fill="none"
              transform="rotate(-90 12 12)"
            />
          </svg>
        )}

        {task.status === 'completed' && (
          <ToastStatus
            status={warning || task.ocrLanguageWarning ? 'warning' : 'success'}
            label={t('modals.uploadDoc.progress.completed')}
          />
        )}

        {task.status === 'failed' && (
          <ToastStatus
            status="destructive"
            label={t('modals.uploadDoc.progress.failed')}
          />
        )}
      </ToastItem>

      {task.status === 'completed' && task.ocrLanguageWarning && (
        <ToastMessage className="wrap-anywhere">
          {ocrLanguageMessage(
            t,
            task.ocrLanguageWarning,
            'source',
            task.fileName,
          )}
        </ToastMessage>
      )}
      {warning && <ToastMessage>{warning}</ToastMessage>}

      {task.status === 'failed' && task.errorMessage && (
        <ToastMessage variant="destructive">{task.errorMessage}</ToastMessage>
      )}

      {task.status === 'failed' && task.duplicateOf && (
        // The source it already is: open or sync that one instead.
        <div className="border-border/50 border-b px-5 pb-3 last:border-b-0">
          <DuplicateSourceActions
            source={task.duplicateOf}
            onDone={() => dispatch(dismissUploadTask(task.id))}
          />
        </div>
      )}
    </>
  );
}

function getStatusHeading(
  status: UploadTask['status'],
  t: ReturnType<typeof useTranslation>['t'],
): string {
  switch (status) {
    case 'preparing':
      return t('modals.uploadDoc.progress.wait');
    case 'uploading':
    case 'training':
      return t('modals.uploadDoc.progress.upload');
    case 'completed':
      return t('modals.uploadDoc.progress.completed');
    case 'failed':
      return t('modals.uploadDoc.progress.failed');
    default:
      return t('modals.uploadDoc.progress.preparing');
  }
}
