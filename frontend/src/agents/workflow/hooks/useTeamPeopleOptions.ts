import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import teamsService, {
  type TeamMember,
} from '../../../api/services/teamsService';
import { selectToken } from '../../../preferences/preferenceSlice';
import { truncateSub } from '../../../teams/page/teamGrants';
import { personLabel } from '../../../utils/personLabel';

export type PersonOption = { value: string; label: string };

/**
 * The options of a "Specific people" picker: the team's members, one entry
 * per person, labelled by name or email. People already picked who are not
 * listed still show, by id: marked as no longer in the team once the list has
 * loaded, unmarked while it is unknown (it failed to load or is loading).
 *
 * Args:
 *   teamId: The team; null in Personal.
 *   enabled: Load the members only while the picker shows.
 *   selected: The people picked so far.
 *
 * Returns:
 *   The options.
 */
export function useTeamPeopleOptions(
  teamId: string | null,
  enabled: boolean,
  selected: string[],
): PersonOption[] {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [members, setMembers] = useState<TeamMember[]>([]);
  // Whether ``members`` is the team's list, so a picked person missing from it has left.
  const [loaded, setLoaded] = useState(false);
  const wanted = Boolean(teamId) && enabled;
  useEffect(() => {
    if (!wanted || !teamId) return;
    let cancelled = false;
    setLoaded(false);
    teamsService
      .listMembers(teamId, token)
      .then((response) => {
        if (cancelled) return;
        const rows = (response?.members ?? []) as TeamMember[];
        // One entry per person: the list may repeat one per role source.
        setMembers(
          Array.from(new Map(rows.map((m) => [m.user_id, m])).values()),
        );
        setLoaded(true);
      })
      .catch(() => {
        // The picker stays empty; the picked people still show by id.
        if (!cancelled) {
          setMembers([]);
          setLoaded(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [wanted, teamId, token]);

  return useMemo(() => {
    const options = members.map((member) => ({
      value: member.user_id,
      label: personLabel(member) ?? truncateSub(member.user_id),
    }));
    const listed = new Set(options.map((option) => option.value));
    selected
      .filter((id) => !listed.has(id))
      .forEach((id) =>
        options.push({
          value: id,
          label: loaded
            ? t('agents.workflow.askPerson.who.personLeft', {
                id: truncateSub(id),
                interpolation: { escapeValue: false },
              })
            : truncateSub(id),
        }),
      );
    return options;
  }, [members, loaded, selected, t]);
}
