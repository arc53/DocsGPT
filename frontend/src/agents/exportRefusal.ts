import type { TFunction } from 'i18next';

import { intlLocale } from '../utils/dateTimeUtils';
import { unnamedResourceLabel } from './components/ResourceStatusNotice';

/** An item that blocks an agent's export, from a 403 `export_access_required`. */
export type ExportBlocker = {
  type: 'source' | 'tool' | 'prompt' | 'folder' | 'model' | 'workflow';
  id: string;
  /** Null when the reader may not learn it. */
  name: string | null;
  reason: string;
};

const REASON_KEYS = [
  ['access', 'agents.exportBlocked.access'],
  ['private', 'agents.exportBlocked.private'],
  ['team_locked', 'agents.exportBlocked.teamLocked'],
] as const;

/**
 * What stops an export and what to do about it, one line per kind of
 * refusal. Items nobody can give access to are never listed as ones to
 * request it for.
 *
 * Args:
 *   items: The refusal's `items`; an older API sends none.
 *
 * Returns:
 *   The lines to show, or the general rule when no item is listed.
 */
export function exportAccessLines(
  t: TFunction,
  items: ExportBlocker[] | undefined,
): string[] {
  const list = new Intl.ListFormat(intlLocale(), {
    type: 'conjunction',
  });
  const plain = { interpolation: { escapeValue: false } };
  const lines = REASON_KEYS.flatMap(([reason, key]) => {
    const labels = (items ?? [])
      .filter((item) => item.reason === reason)
      .map((item) =>
        item.name
          ? t(`agents.exportBlocked.named.${item.type}`, {
              ...plain,
              name: item.name,
            })
          : unnamedResourceLabel(t, item),
      );
    return labels.length
      ? [t(key, { ...plain, items: list.format(labels) })]
      : [];
  });
  return lines.length ? lines : [t('agents.exportAccessRequired')];
}
