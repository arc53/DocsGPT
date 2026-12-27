import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { FormField } from '@/components/ui/form-field';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';

import { formatCount } from '../../utils/dateTimeUtils';
import {
  descriptionMax,
  nameTaken,
  RESERVED_TOPIC_NAME,
  TOPIC_NAME_MAX,
  units,
} from '../analyticsConfig';
import type { AnalyticsTopic } from '../types';

export type TopicText = Pick<AnalyticsTopic, 'name' | 'description'>;

/** The description's counter shows past this share of its budget. */
const COUNTER_FROM = 0.8;

/** Length in code points, as the server counts a name. */
const chars = (text: string) => Array.from(text).length;

/**
 * Name and description shared by the topic editor and the promotion panel.
 * A valid draft uses the server's trimmed strings and character budgets.
 */
export function useTopicFields({
  initial,
  others,
  overlap,
  submitted,
  disabled,
  labelSurface,
  takenMessage,
}: {
  initial?: { name: string | null; description: string };
  others: string[];
  overlap: boolean;
  submitted?: boolean;
  disabled?: boolean;
  labelSurface?: 'card' | 'background';
  takenMessage?: string;
}) {
  const { t } = useTranslation();
  const k = (key: string) => `agents.form.analytics.modal.${key}`;
  const nameRef = useRef<HTMLInputElement>(null);
  const [name, setName] = useState(initial?.name ?? '');
  const [description, setDescription] = useState(initial?.description ?? '');
  const trimmedName = name.trim();
  const trimmedDescription = description.trim();
  const nameError = !trimmedName
    ? t('agents.form.analytics.errors.nameRequired')
    : chars(trimmedName) > TOPIC_NAME_MAX
      ? t('agents.form.analytics.errors.topicNameTooLong', {
          max: formatCount(TOPIC_NAME_MAX),
        })
      : nameTaken(trimmedName, [RESERVED_TOPIC_NAME])
        ? t('agents.form.analytics.errors.topicNameReserved')
        : nameTaken(trimmedName, others)
          ? (takenMessage ?? t('agents.form.analytics.errors.topicNameTaken'))
          : null;
  const max = descriptionMax(overlap);
  const used = units(trimmedDescription);
  const descriptionError =
    used > max
      ? t('agents.form.analytics.errors.topicDescriptionTooLong', {
          max: formatCount(max),
        })
      : null;
  // The budget shows only once it is close.
  const showCount = used > COUNTER_FROM * max;

  // The modal validates on submit. The panel enables Add as the fields become valid.
  const showErrors = submitted ?? Boolean(name || description);
  const draft: TopicText | null =
    nameError || descriptionError
      ? null
      : { name: trimmedName, description: trimmedDescription };
  const fields = (
    <>
      <FormField
        disabled={disabled}
        labelSurface={labelSurface}
        label={t(k('name'))}
        required
        error={showErrors ? nameError : undefined}
      >
        <Input
          ref={nameRef}
          value={name}
          placeholder={t(k('namePlaceholder'))}
          onChange={(event) => setName(event.target.value)}
        />
      </FormField>
      <FormField
        disabled={disabled}
        labelSurface={labelSurface}
        label={t(k('description'))}
        hint={
          <>
            {t(k('descriptionHint'))}
            {showCount && (
              <>
                {' '}
                <span className="tabular-nums">
                  {t('agents.form.analytics.countOf', {
                    count: formatCount(Math.ceil(used)),
                    max: formatCount(max),
                  })}
                </span>
              </>
            )}
          </>
        }
        error={showErrors ? descriptionError : undefined}
      >
        <Textarea
          rows={3}
          value={description}
          placeholder={t(k('descriptionPlaceholder'))}
          onChange={(event) => setDescription(event.target.value)}
        />
      </FormField>
    </>
  );
  return { fields, draft, nameRef, setName, setDescription };
}
