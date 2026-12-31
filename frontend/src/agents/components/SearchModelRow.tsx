import { useTranslation } from 'react-i18next';

import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { SettingRow } from '@/components/ui/setting-row';

import type { ModelGroups } from '../../models/modelGroups';
import type { Model } from '../../models/types';

// Select needs a nonempty value for off, which is stored as null.
const OFF = '__off__';

interface SearchModelRowProps {
  /** `config.search_model`; null or absent is off. */
  value: string | null | undefined;
  /** The models the agent form offers, the saved one included. */
  groups: ModelGroups<Model>;
  /**
   * Shown in place of a saved model that `groups` doesn't hold (no longer
   * available, or not the caller's to list); null while it can be named.
   */
  missingLabel: string | null;
  /** Read-only, for a caller without `edit_policy`. */
  disabled?: boolean;
  onChange: (modelId: string | null) => void;
}

/**
 * The Search model row of an agent's Advanced settings: the model that runs
 * the knowledge searches before the agent's own model answers. Off saves
 * null, which leaves the searching to the agent's model.
 *
 * Render inside a `SettingRows`.
 */
export default function SearchModelRow({
  value,
  groups,
  missingLabel,
  disabled = false,
  onChange,
}: SearchModelRowProps) {
  const { t } = useTranslation();
  const sections = [
    {
      label: t('settings.customModels.modelsGroup.builtin'),
      models: groups.builtin,
    },
    { label: t('settings.customModels.team.pickerGroup'), models: groups.team },
    { label: t('settings.customModels.modelsGroup.user'), models: groups.user },
  ].filter((section) => section.models.length > 0);
  const items = (models: Model[]) =>
    models.map((model) => (
      <SelectItem key={model.id} value={model.id}>
        {model.display_name}
      </SelectItem>
    ));
  return (
    <SettingRow
      label={t('agents.form.advanced.searchModel')}
      description={t('agents.form.advanced.searchModelDescription')}
      alignStart
      stack
    >
      <Select
        value={missingLabel ? '' : value || OFF}
        // A cost control, so policy (`edit_policy`) like the usage limits.
        disabled={disabled}
        onValueChange={(id) => {
          if (id) onChange(id === OFF ? null : id);
        }}
      >
        <SelectTrigger
          className="w-full sm:w-auto sm:max-w-72 sm:min-w-52"
          size="field"
        >
          <SelectValue placeholder={missingLabel ?? undefined} />
        </SelectTrigger>
        <SelectContent fit capped>
          <SelectItem value={OFF}>
            {t('agents.form.advanced.searchModelOff')}
          </SelectItem>
          {/* Headings only once there are custom models to tell apart. */}
          {sections.length > 1
            ? sections.map((section) => (
                <SelectGroup key={section.label}>
                  <SelectLabel>{section.label}</SelectLabel>
                  {items(section.models)}
                </SelectGroup>
              ))
            : sections.map((section) => items(section.models))}
        </SelectContent>
      </Select>
    </SettingRow>
  );
}
