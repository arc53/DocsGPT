import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import teamsService, {
  type TeamMember,
} from '../../../api/services/teamsService';
import { selectToken } from '../../../preferences/preferenceSlice';
import { personLabel, truncateSub } from '../../../utils/personLabel';

export type PersonOption = { value: string; label: string };

/** Where the team's member list is: loading, failed to load, or read. */
export type TeamPeopleStatus = 'loading' | 'error' | 'ready';

export type TeamPeople = {
  options: PersonOption[];
  status: TeamPeopleStatus;
  /** Loads the members again, after a failed load. */
  retry: () => void;
};

/**
 * The options of a "Specific people" picker: the team's members, one entry
 * per person, labelled by name or email. People already picked who are not
 * listed still show, by id: marked as no longer in the team once the list has
 * loaded, unmarked while it is unknown (it failed to load or is loading).
 *
 * Loads the members when it mounts: call it from the picker itself
 * (`TeamPeoplePicker`), so nothing loads while the picker is hidden. The
 * members are kept by team, so another team's list never shows while its
 * own loads.
 *
 * Args:
 *   teamId: The team; null in Personal.
 *   selected: The people picked so far.
 *
 * Returns:
 *   The options, where the member list is, and a retry for a failed load.
 */
export function useTeamPeopleOptions(
  teamId: string | null,
  selected: string[],
): TeamPeople {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  // The last answer, for the team it was asked for; null members: it failed.
  const [result, setResult] = useState<{
    teamId: string;
    members: TeamMember[] | null;
  } | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!teamId) return;
    let cancelled = false;
    teamsService
      .listMembers(teamId, token)
      .then((response) => {
        if (cancelled) return;
        const rows = (response?.members ?? []) as TeamMember[];
        // One entry per person: the list may repeat one per role source.
        setResult({
          teamId,
          members: Array.from(
            new Map(rows.map((m) => [m.user_id, m])).values(),
          ),
        });
      })
      .catch(() => {
        // The picked people still show by id.
        if (!cancelled) setResult({ teamId, members: null });
      });
    return () => {
      cancelled = true;
    };
  }, [teamId, token, attempt]);

  const current = teamId && result?.teamId === teamId ? result : null;
  const status: TeamPeopleStatus = !teamId
    ? 'ready'
    : !current
      ? 'loading'
      : current.members
        ? 'ready'
        : 'error';
  const members = current?.members ?? null;
  // Whether ``members`` is the team's list, so a picked person missing from it has left.
  const loaded = members !== null;

  const retry = useCallback(() => {
    setResult(null);
    setAttempt((n) => n + 1);
  }, []);

  const options = useMemo(() => {
    const listed: PersonOption[] = (members ?? []).map((member) => ({
      value: member.user_id,
      label: personLabel(member) ?? truncateSub(member.user_id),
    }));
    const ids = new Set(listed.map((option) => option.value));
    selected
      .filter((id) => !ids.has(id))
      .forEach((id) =>
        listed.push({
          value: id,
          label: loaded
            ? t('agents.workflow.askPerson.who.personLeft', {
                id: truncateSub(id),
                interpolation: { escapeValue: false },
              })
            : truncateSub(id),
        }),
      );
    return listed;
  }, [members, loaded, selected, t]);

  return { options, status, retry };
}
