import { ownsTeam } from './teamTabs';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import teamsService, {
  isOutsidePolicy,
  OUTSIDE_POLICIES,
  type OutsidePolicy,
  teamErrorMessage,
  type TeamOutside,
  type TeamRole,
} from '../../api/services/teamsService';

import { Alert, AlertDescription } from '../../components/ui/alert';
import { FormField } from '../../components/ui/form-field';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { RadioGroup, RadioGroupItem } from '../../components/ui/radio-group';
import { SectionHeader } from '../../components/ui/section-header';
import { Textarea } from '../../components/ui/textarea';
import { useQueuedSave } from '../../hooks/useQueuedSave';
import { selectToken } from '../../preferences/preferenceSlice';
import { AppDispatch } from '../../store';
import { decodeJwtPayload } from '../../utils/jwtUtils';
import { loadWorkspaces } from '../../workspace/workspaceSlice';
import { loadTeams, setTeamOutsidePolicy, type Team } from '../teamsSlice';
import OutsidePolicyConfirm from './OutsidePolicyConfirm';

/**
 * Whether a field still says what the team says. Saves here send it
 * trimmed; an API client may have stored it padded.
 */
const matches = (value: string, saved: string): boolean =>
  value.trim() === saved.trim();

type SettingsTabProps = {
  team: Team;
  /** The caller's role in the team (owner or admin; others never see the tab). */
  role: TeamRole;
  /** Called with whether the name or description has unsaved changes. */
  onDirtyChange?: (dirty: boolean) => void;
  /**
   * Called with the save the page's leave dialog offers: set while the
   * changes can be saved, null while nothing is unsaved or the name is
   * blank. It rejects with the message to show when the save fails.
   */
  onLeaveSave?: (save: (() => Promise<void>) | null) => void;
};

/* The settings tab owns the draft. Its page and leave prompt share a queued save. */
export default function SettingsTab({
  team,
  role,
  onDirtyChange,
  onLeaveSave,
}: SettingsTabProps) {
  const { t } = useTranslation();
  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const [name, setName] = useState(team.name);
  const [description, setDescription] = useState(team.description ?? '');

  const [saveError, setSaveError] = useState<string | null>(null);

  // The policy picked and waiting on its confirm, and what the team has
  // outside (the confirm counts it).
  const [policyPick, setPolicyPick] = useState<OutsidePolicy | null>(null);
  const [outside, setOutside] = useState<TeamOutside | null>(null);

  const currentUserId = useMemo(() => {
    const payload = token ? decodeJwtPayload(token) : null;
    return typeof payload?.sub === 'string' ? payload.sub : undefined;
  }, [token]);
  const isOwner = ownsTeam(team, role, currentUserId);

  // Another team: show what it says. The same one refreshed (renamed
  // elsewhere, or reloaded after a save): take the new value only into a
  // field that still says what the team said before, or what a save sent
  // it since, so what was typed while a save's refresh was out stays.
  const synced = useRef({
    id: team.id,
    name: team.name,
    description: team.description ?? '',
  });
  useEffect(() => {
    const last = synced.current;
    const next = {
      id: team.id,
      name: team.name,
      description: team.description ?? '',
    };
    synced.current = next;
    const otherTeam = last.id !== next.id;
    setName((value) =>
      otherTeam || matches(value, last.name) ? next.name : value,
    );
    setDescription((value) =>
      otherTeam || matches(value, last.description) ? next.description : value,
    );
  }, [team.id, team.name, team.description]);

  const dirty =
    !matches(name, team.name) || !matches(description, team.description ?? '');

  // The page's exits ask before leaving unsaved changes; once the tab
  // closes there is nothing left to lose.
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  // Rejects with the message to show, so the leave dialog can keep it open.
  // The header Save and the leave dialog's share one queue: a save asked
  // for while another runs waits, then sends the form as it stands.
  const saveTeam = useQueuedSave(async () => {
    setSaveError(null);
    try {
      const sent = { name: name.trim(), description: description.trim() };
      let res;
      try {
        res = await teamsService.update(team.id, sent, token);
      } catch (error) {
        throw new Error(
          teamErrorMessage(t, error, t('settings.teams.updateFailed')),
          { cause: error },
        );
      }
      if (!res || res.success === false)
        throw new Error(res?.message ?? t('settings.teams.updateFailed'));
      // The team now says what was sent: a field still saying it takes
      // what the refresh brings (renamed elsewhere meanwhile or not).
      synced.current = { id: team.id, ...sent };
      dispatch(loadTeams({ token }));
      dispatch(loadWorkspaces({ token }));
    } catch (error) {
      setSaveError((error as Error).message);
      throw error;
    }
  });

  const canSave = dirty && name.trim() !== '';
  useEffect(() => {
    onLeaveSave?.(canSave ? saveTeam : null);
  }, [canSave, saveTeam, onLeaveSave]);
  useEffect(() => () => onLeaveSave?.(null), [onLeaveSave]);

  const policy = isOutsidePolicy(team.outside_policy)
    ? team.outside_policy
    : null;
  // The server decides who may change it: the Owner, or an Admin while the
  // team isn't locked.
  const canSetPolicy = team.can_set_outside_policy === true;

  const pickPolicy = (value: string) => {
    if (!isOutsidePolicy(value) || value === policy || !canSetPolicy) return;
    setPolicyPick(value);
    setOutside(null);
    teamsService
      .getOutside(team.id, token)
      .then((res) => setOutside(res))
      .catch(() => {
        // The confirm says what pauses without the numbers.
      });
  };

  const confirmPolicy = (next: OutsidePolicy) =>
    dispatch(
      setTeamOutsidePolicy({ teamId: team.id, policy: next, token }),
    ).unwrap();

  return (
    <div className="flex flex-col gap-8">
      <section className="flex flex-col gap-4">
        <SectionHeader
          as="h4"
          size="sm"
          title={t('settings.teams.settingsTab.details')}
        />
        <FormField label={t('settings.teams.teamNamePlaceholder')}>
          <Input
            type="text"
            name="team-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </FormField>
        <FormField label={t('settings.teams.descriptionLabel')}>
          <Textarea
            rows={3}
            resize="none"
            placeholder={t('settings.teams.descriptionPlaceholder')}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </FormField>
        {saveError && (
          <Alert variant="destructive">
            <AlertDescription>{saveError}</AlertDescription>
          </Alert>
        )}
      </section>

      {policy && (
        <section className="border-border flex flex-col gap-4 border-t pt-6">
          <SectionHeader
            as="h4"
            size="sm"
            title={t('settings.teams.outside.title')}
            description={t('settings.teams.outside.description')}
          />
          <RadioGroup
            value={policy}
            onValueChange={pickPolicy}
            aria-label={t('settings.teams.outside.label')}
            aria-describedby={
              canSetPolicy ? undefined : 'team-outside-policy-reason'
            }
          >
            {OUTSIDE_POLICIES.map((option) => {
              const id = `team-outside-policy-${option}`;
              return (
                <div key={option} className="flex items-start gap-3">
                  <RadioGroupItem
                    id={id}
                    value={option}
                    disabled={!canSetPolicy}
                    aria-describedby={`${id}-hint`}
                    className="mt-0.5"
                  />
                  <div className="flex min-w-0 flex-col gap-1">
                    <Label htmlFor={id}>
                      {t(`settings.teams.outside.policy.${option}`)}
                    </Label>
                    <p
                      id={`${id}-hint`}
                      className="text-muted-foreground text-sm"
                    >
                      {t(`settings.teams.outside.hint.${option}`)}
                    </p>
                  </div>
                </div>
              );
            })}
          </RadioGroup>
          {!canSetPolicy && (
            <p
              id="team-outside-policy-reason"
              className="text-muted-foreground text-sm"
            >
              {policy === 'locked'
                ? t('settings.teams.outside.ownerOnly')
                : t('settings.teams.errors.roleRequired')}
            </p>
          )}
        </section>
      )}

      {policy && (
        <OutsidePolicyConfirm
          teamName={team.name}
          from={policy}
          to={policyPick}
          isOwner={isOwner}
          counts={
            outside
              ? {
                  shares: outside.shares?.length ?? 0,
                  published: outside.published?.length ?? 0,
                }
              : null
          }
          onClose={() => setPolicyPick(null)}
          onConfirm={confirmPolicy}
        />
      )}
    </div>
  );
}
