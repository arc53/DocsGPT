import type { TFunction } from 'i18next';

import { isReader, personLabel } from '../utils/personLabel';
import type { ResourceSponsor } from './types';

/**
 * "Added by …" for a tool, source or prompt that runs with an editor's
 * access (`resource_sponsors`), shown where it is picked: "Added by you" for
 * the reader, the person's name, or "Added by someone else" for someone the
 * reader doesn't know.
 *
 * Args:
 *   t: The translate function.
 *   sponsors: The agent's or workflow's `resource_sponsors`.
 *   readerId: The reader's user id, when known.
 *   type: The item's kind.
 *   id: The item's id.
 *
 * Returns:
 *   The line, or null when no active sponsor runs it.
 */
export function sponsorAddedBy(
  t: TFunction,
  sponsors: ResourceSponsor[] | undefined,
  readerId: string | undefined,
  type: ResourceSponsor['type'],
  id: string,
): string | null {
  const sponsor = (sponsors ?? []).find(
    (item) =>
      item.active &&
      item.type === type &&
      item.id.toLowerCase() === id.toLowerCase(),
  );
  if (!sponsor) return null;
  if (isReader(sponsor, readerId)) return t('agents.form.sponsors.addedByYou');
  const person = sponsor.user_id ? personLabel(sponsor) : null;
  return person
    ? t('agents.form.sponsors.addedBy', {
        person,
        interpolation: { escapeValue: false },
      })
    : t('agents.form.sponsors.addedByOther');
}
