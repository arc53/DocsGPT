import { useTranslation } from 'react-i18next';

import { EMPTY_VALUE, formatDateOnly } from '../../utils/dateTimeUtils';
import { StatusMark, StatusTag } from '../ui/status-mark';
import {
  type FetchLevel,
  fetchLevel,
  folderFetchLevel,
  type FolderFetchCounts,
} from './fetchLevels';
import type { FetchFailure } from './types';

/** The tag word of a fetch level. */
function useFetchWord(): (level: FetchLevel) => string {
  const { t } = useTranslation();
  return (level) =>
    level === 'warning'
      ? t('settings.sources.fetchFailing')
      : t('settings.sources.fetchRetrying');
}

/**
 * A file's fetch state after its name in a table row or a navigator item:
 * a warning icon once stale (since when, the last error in the tooltip), an
 * info icon while the next sync retries. Nothing for a file that fetches.
 */
export function FileFetchMark({
  failure,
  focusable = true,
}: {
  failure?: FetchFailure | null;
  focusable?: boolean;
}) {
  const { t } = useTranslation();
  const word = useFetchWord();
  const level = fetchLevel(failure);
  if (!level || !failure) return null;
  const error = failure.error || EMPTY_VALUE;
  const hint =
    level === 'warning'
      ? t('settings.sources.staleHint', {
          when: failure.since ? formatDateOnly(failure.since) : EMPTY_VALUE,
          error,
          interpolation: { escapeValue: false },
        })
      : t('settings.sources.fetchRetryingHint', {
          count: Number(failure.failures) || 1,
          error,
          interpolation: { escapeValue: false },
        });
  return (
    <StatusMark
      level={level}
      label={word(level)}
      hint={hint}
      focusable={focusable}
    />
  );
}

/**
 * A folder's mark: its worst file's icon, the tooltip counting the files
 * under it that couldn't be fetched and those being retried.
 */
export function FolderFetchMark({
  counts,
  focusable = true,
}: {
  counts?: FolderFetchCounts | null;
  focusable?: boolean;
}) {
  const { t } = useTranslation();
  const word = useFetchWord();
  const level = folderFetchLevel(counts);
  if (!level || !counts) return null;
  const hint = [
    counts.failing > 0
      ? t('settings.sources.folderFetchFailing', { count: counts.failing })
      : null,
    counts.retrying > 0
      ? t('settings.sources.folderFetchRetrying', { count: counts.retrying })
      : null,
  ]
    .filter(Boolean)
    .join(' · ');
  return (
    <StatusMark
      level={level}
      label={word(level)}
      hint={hint}
      focusable={focusable}
    />
  );
}

/** The open file's fetch state as a tag after its name (the item bar). */
export function FileFetchTag({ failure }: { failure?: FetchFailure | null }) {
  const word = useFetchWord();
  const level = fetchLevel(failure);
  return level ? <StatusTag level={level} label={word(level)} /> : null;
}
