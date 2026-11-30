import { useId } from 'react';
import { useTranslation } from 'react-i18next';

import { FormField } from '@/components/ui/form-field';
import { Label } from '@/components/ui/label';
import { MultiSelect } from '@/components/ui/multi-select';
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { SettingRow } from '@/components/ui/setting-row';

import type { AskPersonWait } from '../types/workflow';
import {
  MAX_UNATTENDED_PEOPLE,
  normalizeUnattendedApprovals,
  type UnattendedApprovals,
  type UnattendedAskMode,
  UNATTENDED_ASK_MODES,
  unattendedApprovalsProblem,
} from '../unattendedApprovals';
import {
  type AskPersonWorkspace,
  WAIT_OPTIONS,
  waitLabel,
} from '../workflow/askPersonConfig';
import { useTeamPeopleOptions } from '../workflow/hooks/useTeamPeopleOptions';

const KEY = 'agents.form.advanced.unattended';

const WHO_KEYS: Record<UnattendedAskMode, string> = {
  starter: `${KEY}.who.starter`,
  roles: `${KEY}.who.admins`,
  people: `${KEY}.who.people`,
};

interface UnattendedApprovalsRowProps {
  /** `config.unattended_approvals` as stored (absent is deny). */
  value: unknown;
  /** Where the agent lives: in Personal its owner is asked. */
  workspace: AskPersonWorkspace;
  /** Read-only, for a caller without `edit_policy`. */
  disabled?: boolean;
  onChange: (next: UnattendedApprovals) => void;
}

/**
 * The agent's answer to a tool call that needs approval when nobody is in
 * the chat (scheduled, webhook and API runs): deny it (the default), or ask
 * in Activity and wait, with who is asked and for how long.
 */
export default function UnattendedApprovalsRow({
  value,
  workspace,
  disabled = false,
  onChange,
}: UnattendedApprovalsRowProps) {
  const { t } = useTranslation();
  const id = useId();
  const setting = normalizeUnattendedApprovals(value);
  const asking = setting.mode === 'ask';
  // The row shows only for an agent type the setting applies to: checked as classic.
  const problem = unattendedApprovalsProblem(value, 'classic', workspace);
  const teamId = workspace.personal ? null : workspace.teamId;
  const peopleOptions = useTeamPeopleOptions(
    teamId,
    asking && setting.ask.mode === 'people',
    setting.ask.people,
  );

  const update = (patch: Partial<UnattendedApprovals>) =>
    onChange({ ...setting, ...patch });
  const updateAsk = (patch: Partial<UnattendedApprovals['ask']>) =>
    update({ ask: { ...setting.ask, ...patch } });

  const option = (mode: 'deny' | 'ask', children?: React.ReactNode) => {
    const itemId = `${id}-${mode}`;
    return (
      <div className="flex items-start gap-3">
        <RadioGroupItem
          id={itemId}
          value={mode}
          aria-describedby={`${itemId}-hint`}
          className="mt-0.5"
        />
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <Label htmlFor={itemId}>{t(`${KEY}.${mode}`)}</Label>
          <p id={`${itemId}-hint`} className="text-muted-foreground text-xs">
            {t(`${KEY}.${mode}Hint`)}
          </p>
          {children}
        </div>
      </div>
    );
  };

  return (
    <SettingRow
      as="h3"
      label={t(`${KEY}.title`)}
      description={t(`${KEY}.hint`)}
      after={
        <RadioGroup
          value={setting.mode}
          disabled={disabled}
          onValueChange={(mode) => update({ mode: mode as 'deny' | 'ask' })}
          aria-label={t(`${KEY}.title`)}
          className="mt-1"
        >
          {option('deny')}
          {option(
            'ask',
            asking && (
              <div className="flex flex-col gap-5 pt-5">
                {workspace.personal ? (
                  <p className="text-foreground text-sm">
                    {t(`${KEY}.who.personal`)}
                  </p>
                ) : (
                  <FormField
                    label={t(`${KEY}.who.label`)}
                    labelSurface="background"
                  >
                    <Select
                      value={setting.ask.mode}
                      disabled={disabled}
                      onValueChange={(mode) =>
                        updateAsk({ mode: mode as UnattendedAskMode })
                      }
                    >
                      <SelectTrigger size="field" className="w-full">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {UNATTENDED_ASK_MODES.map((mode) => (
                          <SelectItem key={mode} value={mode}>
                            {t(WHO_KEYS[mode])}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </FormField>
                )}
                {!workspace.personal && setting.ask.mode === 'people' && (
                  <FormField
                    label={t(`${KEY}.who.peopleLabel`)}
                    labelSurface="background"
                    error={
                      problem
                        ? t(`${KEY}.errors.${problem}`, {
                            max: MAX_UNATTENDED_PEOPLE,
                          })
                        : undefined
                    }
                  >
                    <MultiSelect
                      options={peopleOptions}
                      selected={setting.ask.people}
                      onChange={(people) => updateAsk({ people })}
                      placeholder={t(
                        'agents.workflow.askPerson.who.peoplePlaceholder',
                      )}
                      searchPlaceholder={t(
                        'agents.workflow.askPerson.who.peopleSearch',
                      )}
                      emptyText={t('agents.workflow.askPerson.who.peopleEmpty')}
                      disabled={disabled}
                    />
                  </FormField>
                )}
                <FormField
                  label={t(`${KEY}.wait`)}
                  labelSurface="background"
                  hint={t(`${KEY}.waitHint`)}
                >
                  <Select
                    value={setting.wait}
                    disabled={disabled}
                    onValueChange={(wait) =>
                      update({ wait: wait as AskPersonWait })
                    }
                  >
                    <SelectTrigger size="field" className="w-full">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {WAIT_OPTIONS.map((wait) => (
                        <SelectItem key={wait} value={wait}>
                          {waitLabel(t, wait)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </FormField>
              </div>
            ),
          )}
        </RadioGroup>
      }
    />
  );
}
