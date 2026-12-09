import { useTranslation } from 'react-i18next';

import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { Textarea } from '../components/ui/textarea';

/** Longest name and description the API takes (`PATCH /api/sources/<id>`). */
export const SOURCE_NAME_MAX = 255;
export const SOURCE_DESCRIPTION_MAX = 2000;

export type SourceDetails = { name: string; description: string };

/**
 * The fields to change for a source's details, trimmed: only what differs
 * from `saved`. An empty name is never sent (the form refuses it).
 */
export function sourceDetailsChanges(
  saved: SourceDetails,
  value: SourceDetails,
): Partial<SourceDetails> {
  const changes: Partial<SourceDetails> = {};
  const name = value.name.trim();
  const description = value.description.trim();
  if (name && name !== saved.name.trim()) changes.name = name;
  if (description !== saved.description.trim())
    changes.description = description;
  return changes;
}

interface SourceDetailsFieldsProps {
  value: SourceDetails;
  onChange: (value: SourceDetails) => void;
  /** A viewer sees the fields, greyed. */
  disabled?: boolean;
}

/**
 * A source's name and description, at the top of its settings. Agents and
 * folders refer to the source by id, so a rename changes only what they show.
 */
export default function SourceDetailsFields({
  value,
  onChange,
  disabled = false,
}: SourceDetailsFieldsProps) {
  const { t } = useTranslation();
  const nameMissing = !value.name.trim();
  return (
    <div className="flex flex-col gap-5">
      <FormField
        label={t('settings.sources.configModal.name')}
        required
        error={
          nameMissing && !disabled
            ? t('settings.sources.configModal.nameRequired')
            : undefined
        }
        disabled={disabled}
      >
        <Input
          value={value.name}
          maxLength={SOURCE_NAME_MAX}
          onChange={(event) => onChange({ ...value, name: event.target.value })}
        />
      </FormField>
      <FormField
        label={t('settings.sources.configModal.description')}
        hint={
          disabled
            ? undefined
            : t('settings.sources.configModal.descriptionHint')
        }
        disabled={disabled}
      >
        <Textarea
          value={value.description}
          rows={3}
          maxLength={SOURCE_DESCRIPTION_MAX}
          onChange={(event) =>
            onChange({ ...value, description: event.target.value })
          }
        />
      </FormField>
    </div>
  );
}
