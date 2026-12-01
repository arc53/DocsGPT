import { useTranslation } from 'react-i18next';

import { EmptyState } from '@/components/ui/empty-state';
import { MultiSelect } from '@/components/ui/multi-select';

import { useTeamPeopleOptions } from '../hooks/useTeamPeopleOptions';

interface TeamPeoplePickerProps {
  /** The team whose members are offered; null in Personal (nobody listed). */
  teamId: string | null;
  /** The user ids picked so far. */
  selected: string[];
  onChange: (people: string[]) => void;
  disabled?: boolean;
}

/**
 * The "Specific people" picker: the team's members, loaded while it shows.
 * People picked who are no longer in the team stay listed, marked as gone.
 * A failed load says so under the picker, with Retry; the picks stay.
 */
export default function TeamPeoplePicker({
  teamId,
  selected,
  onChange,
  disabled,
}: TeamPeoplePickerProps) {
  const { t } = useTranslation();
  const { options, status, retry } = useTeamPeopleOptions(teamId, selected);
  return (
    <>
      <MultiSelect
        options={options}
        selected={selected}
        onChange={onChange}
        placeholder={t('agents.workflow.askPerson.who.peoplePlaceholder')}
        searchPlaceholder={t('agents.workflow.askPerson.who.peopleSearch')}
        emptyText={
          status === 'loading'
            ? t('loading')
            : t('agents.workflow.askPerson.who.peopleEmpty')
        }
        disabled={disabled}
      />
      {status === 'error' && (
        <EmptyState
          size="xs"
          tone="destructive"
          illustration="none"
          title={t('settings.teams.membersLoadError')}
          onRetry={retry}
        />
      )}
    </>
  );
}
