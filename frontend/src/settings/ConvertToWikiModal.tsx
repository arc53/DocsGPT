import { type ReactNode, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { LoadingState } from '@/components/ui/loading-state';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { Modal, ModalActions } from '../components/ui/modal';
import { SettingRow, SettingRows } from '../components/ui/setting-row';
import { Switch } from '../components/ui/switch';
import { ActiveState, Doc } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import { newIdempotencyKey } from '../utils/idempotency';

import {
  ConvertSummary,
  pollTaskOnce,
  startWikiConversion,
} from './wikiConvertUtils';

const POLL_INTERVAL_MS = 2000;

type Phase = 'confirm' | 'converting' | 'summary' | 'error';

interface ConvertToWikiModalProps {
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  document: Doc | null;
  onConverted: () => void;
}

export default function ConvertToWikiModal({
  modalState,
  setModalState,
  document,
  onConverted,
}: ConvertToWikiModalProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);

  const [phase, setPhase] = useState<Phase>('confirm');
  const [error, setError] = useState<string | null>(null);
  const [summary, setSummary] = useState<ConvertSummary | null>(null);
  const [moveAgents, setMoveAgents] = useState(false);
  const moveAgentsId = useId();
  const pollTimer = useRef<number | null>(null);
  // One key per opening: a repeat of this conversion reuses its copy.
  const idempotencyKey = useRef(newIdempotencyKey());
  // A blank source becomes a wiki in place: no copy, no kept original, and
  // its agents already use it. The server refuses move_agents to an editor
  // of someone else's source, so the switch is never shown here.
  const inPlace = Boolean(document?.blank);
  const isActiveRef = useRef(true);

  const clearPoll = () => {
    if (pollTimer.current !== null) {
      window.clearTimeout(pollTimer.current);
      pollTimer.current = null;
    }
  };

  const stopPolling = () => {
    isActiveRef.current = false;
    clearPoll();
  };

  useEffect(() => {
    if (modalState === 'ACTIVE') {
      isActiveRef.current = true;
      setPhase('confirm');
      setError(null);
      setSummary(null);
      setMoveAgents(false);
      idempotencyKey.current = newIdempotencyKey();
    }
    return stopPolling;
  }, [modalState, document]);

  const closeModal = () => {
    stopPolling();
    setModalState('INACTIVE');
  };

  const fail = (message?: string) => {
    setError(message ?? t('settings.sources.wiki.convert.errors.generic'));
    setPhase('error');
  };

  const poll = (taskId: string) => {
    pollTaskOnce(userService, taskId, token)
      .then((result) => {
        if (!isActiveRef.current) return;
        if (result.status === 'pending') {
          pollTimer.current = window.setTimeout(
            () => poll(taskId),
            POLL_INTERVAL_MS,
          );
          return;
        }
        if (result.status === 'done') {
          setSummary(result.summary);
          setPhase('summary');
          onConverted();
          return;
        }
        fail(result.message);
      })
      .catch(() => {
        if (!isActiveRef.current) return;
        fail();
      });
  };

  const handleConvert = async () => {
    if (!document?.id) return;
    setPhase('converting');
    setError(null);
    const start = await startWikiConversion(userService, document.id, token, {
      moveAgents: moveAgents && !inPlace,
      idempotencyKey: idempotencyKey.current,
    });
    if (start.status === 'enabled') {
      setSummary({
        pagesCreated: 0,
        skipped: [],
        agentsMoved: 0,
        agentsMovePending: false,
      });
      setPhase('summary');
      onConverted();
      return;
    }
    if (start.status === 'task') {
      poll(start.taskId);
      return;
    }
    if (start.status === 'forbidden') {
      fail(t('settings.sources.wiki.convert.errors.forbidden'));
      return;
    }
    if (start.status === 'conflict') {
      fail(start.message ?? t('settings.sources.wiki.convert.errors.conflict'));
      return;
    }
    fail(start.message);
  };

  let footer: ReactNode = null;
  if (phase === 'confirm') {
    footer = (
      <ModalActions
        cancelLabel={t('cancel')}
        onCancel={closeModal}
        submitLabel={t('settings.sources.wiki.convert.confirm')}
        onSubmit={handleConvert}
      />
    );
  } else if (phase === 'summary' && summary) {
    footer = (
      <Button type="button" onClick={closeModal} size="lg" shape="pill">
        {t('settings.sources.wiki.convert.done')}
      </Button>
    );
  } else if (phase === 'error') {
    footer = (
      <Button
        type="button"
        variant="ghost"
        onClick={closeModal}
        size="lg"
        shape="pill"
      >
        {t('cancel')}
      </Button>
    );
  }

  return (
    <Modal
      open={modalState === 'ACTIVE'}
      onOpenChange={(o) => !o && closeModal()}
      title={t('settings.sources.wiki.convert.title')}
      description={
        phase === 'confirm'
          ? document?.name
            ? t(
                inPlace
                  ? 'settings.sources.wiki.convert.introInPlace'
                  : 'settings.sources.wiki.convert.intro',
                { name: document.name, interpolation: { escapeValue: false } },
              )
            : t(
                inPlace
                  ? 'settings.sources.wiki.convert.introInPlaceGeneric'
                  : 'settings.sources.wiki.convert.introGeneric',
              )
          : undefined
      }
      footer={footer}
      mobileVariant="dialog"
      isPerformingTask={phase === 'converting'}
    >
      <div className="flex flex-col gap-5">
        {phase === 'confirm' && !inPlace && (
          <>
            <ul className="text-muted-foreground list-disc space-y-1.5 pl-5 text-sm">
              <li>{t('settings.sources.wiki.convert.costReparse')}</li>
              <li>{t('settings.sources.wiki.convert.costSkipped')}</li>
              <li>{t('settings.sources.wiki.convert.costOriginal')}</li>
            </ul>
            <SettingRows>
              <SettingRow
                htmlFor={moveAgentsId}
                alignStart
                label={t('settings.sources.wiki.convert.moveAgents.label')}
                description={t(
                  'settings.sources.wiki.convert.moveAgents.description',
                )}
              >
                <Switch
                  id={moveAgentsId}
                  checked={moveAgents}
                  onCheckedChange={setMoveAgents}
                />
              </SettingRow>
            </SettingRows>
          </>
        )}

        {phase === 'converting' && (
          <LoadingState
            fill="block"
            label={t('settings.sources.wiki.convert.inProgress')}
          />
        )}

        {phase === 'summary' && summary && (
          <>
            <Alert variant="success">
              <AlertDescription>
                {[
                  t('settings.sources.wiki.convert.summaryPages', {
                    count: summary.pagesCreated,
                  }),
                  t('settings.sources.wiki.convert.summarySkipped', {
                    count: summary.skipped.length,
                  }),
                  ...(summary.agentsMoved > 0
                    ? [
                        t('settings.sources.wiki.convert.summaryAgents', {
                          count: summary.agentsMoved,
                        }),
                      ]
                    : []),
                ].join(' · ')}
                {summary.sourceId
                  ? ` ${t('settings.sources.wiki.convert.summaryCopy')}`
                  : ''}
                {summary.agentsMovePending
                  ? ` ${t('settings.sources.wiki.convert.summaryAgentsPending')}`
                  : ''}
              </AlertDescription>
            </Alert>
            {summary.skipped.length > 0 && (
              <div className="flex flex-col gap-1.5">
                <p className="text-foreground text-sm font-medium">
                  {t('settings.sources.wiki.convert.skippedHeading')}
                </p>
                <ul className="text-muted-foreground list-disc space-y-1 pl-5 text-xs">
                  {summary.skipped.map((s) => (
                    <li key={s.file} title={s.reason}>
                      {s.file}
                      {s.reason ? ` — ${s.reason}` : ''}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </>
        )}

        {phase === 'error' && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
      </div>
    </Modal>
  );
}
