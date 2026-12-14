import { ACTIONS } from '@/components/ui/actions';
import { ArrowRight } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import { Button } from '@/components/ui/button';

import { requestSync, syncRefusal } from '../connectors/syncRefusal';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';
import { knowledgeLink } from '../settings/knowledgeLink';
import type { DuplicateSource } from './duplicateSource';

export type DuplicateSourceActionsProps = {
  /** The source the refused selection already is. */
  source: DuplicateSource;
  /** Called once either action is taken: the form or the row is done with. */
  onDone?: () => void;
  /**
   * Opens the source instead of this component's own navigation, for a
   * caller that has to leave its own screen first (the connect wizard).
   */
  onOpen?: (source: DuplicateSource) => void;
};

/**
 * What to do instead of adding a source the workspace already has: open the
 * existing one in Knowledge, or sync it now. Shown under the refusal by the
 * forms that add a source, and by the upload card.
 */
export default function DuplicateSourceActions({
  source,
  onDone,
  onOpen,
}: DuplicateSourceActionsProps) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  const [syncing, setSyncing] = useState(false);

  const open = () => {
    if (onOpen) return onOpen(source);
    onDone?.();
    navigate(knowledgeLink({ sourceId: source.id }));
  };

  const sync = async () => {
    const failed = t('settings.sources.errors.sync');
    setSyncing(true);
    try {
      const { accepted, status, data } = await requestSync(
        source.id,
        source.type,
        token,
      );
      dispatch(
        showActionToast(
          accepted
            ? {
                variant: 'success',
                message: t('settings.sources.syncStarted', {
                  name: source.name,
                  interpolation: { escapeValue: false },
                }),
              }
            : {
                variant: 'destructive',
                message: syncRefusal(t, data, {
                  status,
                  fallback: failed,
                  forbidden: true,
                }),
              },
        ),
      );
      if (accepted) onDone?.();
    } catch {
      dispatch(showActionToast({ variant: 'destructive', message: failed }));
    } finally {
      setSyncing(false);
    }
  };

  return (
    <div className="flex flex-wrap gap-2" data-duplicate-source={source.id}>
      <Button type="button" variant="link" size="inline" onClick={open}>
        {t('settings.sources.duplicate.open')}
        <ArrowRight />
      </Button>
      <Button
        place="row"
        type="button"
        variant="outline"
        disabled={syncing}
        onClick={() => void sync()}
      >
        <ACTIONS.syncNow.icon />
        {t('settings.sources.syncNow')}
      </Button>
    </div>
  );
}
