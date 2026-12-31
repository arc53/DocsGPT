import type { TFunction } from 'i18next';
import { useSelector } from 'react-redux';

import { abbreviateCount } from '../components/chunkUtils';
import { selectCurrentTeamConnectors } from '../connectors/connectorsSlice';
import { connectionCan } from '../connectors/teamConnections';
import type { Connection } from '../connectors/types';
import type { Doc } from '../models/misc';
import { formatPayerDate, pauseReasonText } from '../payer/pauseReason';
import {
  PAUSE_REASONS,
  type PauseReason,
  type PausedFor,
  type SourceSyncPaused,
} from '../payer/types';
import {
  roleAtLeast,
  selectCurrentWorkspace,
  selectWorkspaceRoleOrNull,
  type WorkspaceState,
} from '../workspace/workspaceSlice';
import { formatCount } from '../utils/dateTimeUtils';
import { selectInTeam } from './workspaceAccess';

const noEscape = { interpolation: { escapeValue: false } };

const PAUSED = 'settings.sources.syncPaused';

/**
 * Why a sync paused itself after failing (`sync_paused.reason` with its
 * `detail`): over a size cap, nothing but scans that OCR may not read, or
 * too many failures in a row. Sync now, a changed selection or a raised
 * limit resumes it; after too many failures the source's schedule also
 * tries it again, on the date the line gives.
 *
 * @returns The line, or an empty string for another kind of pause, or one
 *   that lacks the numbers its wording needs.
 */
function failurePauseText(
  t: TFunction,
  paused: SourceSyncPaused,
  language?: string,
): string {
  const detail = paused.detail ?? {};
  const limit = typeof detail.limit === 'number' ? detail.limit : null;
  switch (paused.reason) {
    case 'too_many_files':
      return limit === null
        ? ''
        : t(`${PAUSED}.tooManyFiles`, { limit: formatCount(limit) });
    case 'too_many_tokens':
      return limit === null
        ? ''
        : t(`${PAUSED}.tooManyTokens`, { limit: abbreviateCount(limit) });
    case 'too_big_estimated':
      return limit === null || typeof detail.tokens !== 'number'
        ? ''
        : t(`${PAUSED}.tooBigEstimated`, {
            tokens: abbreviateCount(detail.tokens),
            limit: abbreviateCount(limit),
          });
    case 'nothing_fits':
      if (limit === null) return '';
      // Some files wait for OCR that may not run: they are not over the
      // cap, so the line says why they are out too.
      if (detail.ocr)
        return t(`${PAUSED}.nothingFitsOcr`, { limit: abbreviateCount(limit) });
      return detail.file
        ? t(`${PAUSED}.nothingFitsFile`, {
            limit: abbreviateCount(limit),
            file: detail.file,
            ...noEscape,
          })
        : t(`${PAUSED}.nothingFits`, { limit: abbreviateCount(limit) });
    case 'ocr_refused': {
      const key =
        detail.ocr === 'no_payer'
          ? 'ocrNoPayer'
          : detail.ocr === 'off'
            ? 'ocrOff'
            : 'ocrBudget';
      return t(`${PAUSED}.${key}`, {});
    }
    case 'repeated_failures': {
      // Its schedule tries it again at its first sync after the wait, which
      // can be days after the wait is over: the date says when.
      const date = formatPayerDate(detail.retry_at, language);
      return date
        ? t(`${PAUSED}.repeatedFailuresUntil`, {
            count: detail.count ?? 0,
            date,
          })
        : t(`${PAUSED}.repeatedFailures`, { count: detail.count ?? 0 });
    }
    default:
      return '';
  }
}

/**
 * Why a source doesn't sync now, from its `sync_paused`. A team account's
 * pause names whoever connected it: an account pause ("Syncing paused: Lena
 * left Operations.") stops every sync of it, an allowance pause ("Scheduled
 * sync paused: Lena is out of allowance until 1 Dec.") only the schedule,
 * since a person's Sync now is theirs to pay. A team source nobody can pay
 * for reads as before; a sync that paused itself after failing says why
 * ("Sync paused: this selection is too big (about 84M tokens, limit 20M).");
 * a reason the app doesn't know still reads as paused.
 *
 * Args:
 *   t: The translate function.
 *   paused: The source's `sync_paused`; null or undefined while it syncs.
 *   options.connection: The team connection it syncs through, when listed.
 *   options.teamName: The current team's name.
 *   options.me: The reader's user id, to say "you".
 *   options.language: The UI language, for dates.
 *
 * Returns:
 *   The line, or an empty string while it syncs.
 */
export function sourceSyncPausedText(
  t: TFunction,
  paused: SourceSyncPaused | null | undefined,
  {
    connection,
    teamName,
    me,
    language,
  }: {
    connection?: Pick<Connection, 'connected_by'> | null;
    teamName?: string | null;
    me?: string | null;
    language?: string;
  } = {},
): string {
  if (!paused) return '';
  const failed = failurePauseText(t, paused, language);
  if (failed) return failed;
  if (PAUSE_REASONS.includes(paused.reason as PauseReason)) {
    const person = connection?.connected_by;
    const reason = pauseReasonText(
      t,
      paused as PausedFor,
      person?.label || person?.user_id,
      teamName,
      { you: !!me && person?.user_id === me, language },
    );
    if (reason)
      return paused.reason === 'payer_out_of_allowance'
        ? t('settings.sources.syncPaused.scheduled', { reason, ...noEscape })
        : t('settings.sources.syncPaused.account', { reason, ...noEscape });
  }
  const kind = paused.reason === 'sync_no_payer' ? 'noPayer' : 'other';
  const date = formatPayerDate(paused.since, language);
  return date
    ? t(`settings.sources.syncPaused.${kind}Since`, { date })
    : t(`settings.sources.syncPaused.${kind}`);
}

/** The current team's name; null in Personal or a store without workspaces. */
export const useCurrentTeamName = (): string | null =>
  useSelector((state: { workspace?: WorkspaceState }) => {
    if (!state.workspace) return null;
    const row = selectCurrentWorkspace({ workspace: state.workspace });
    return row.kind === 'team' ? row.name || null : null;
  });

/** The current team's connections; none in Personal. */
const NO_CONNECTIONS: Connection[] = [];
export const useTeamConnections = (): Connection[] =>
  useSelector(selectCurrentTeamConnectors)?.connections ?? NO_CONNECTIONS;

/**
 * Whether the caller may change how often a source syncs. A team's source
 * that syncs through an account connected for the team spends the allowance
 * of whoever connected it, so its schedule is the team Admins' to set (the
 * connection's `manage`, or Admin while the team's list hasn't loaded); any
 * other source follows `edit`, which the caller checks.
 *
 * Args:
 *   doc: The source.
 *
 * Returns:
 *   False only for a team connection's source the caller can't manage.
 */
export function useCanChangeSyncSchedule(doc: Doc | null | undefined): boolean {
  const inTeam = useSelector(selectInTeam);
  const role = useSelector(selectWorkspaceRoleOrNull);
  const connections = useTeamConnections();
  if (!inTeam || !doc?.connectionId) return true;
  const connection = connections.find((c) => c.id === doc.connectionId);
  return connection
    ? connectionCan(connection, 'manage')
    : roleAtLeast(role, 'admin');
}

/** A failed sync paused itself. A payer or account pause needs attention. */
export function syncPauseLevel(doc: Doc) {
  const paused = (doc as Doc & { sync_paused?: SourceSyncPaused | null })
    .sync_paused;
  return paused?.reason === 'repeated_failures' ? 'danger' : 'warning';
}
