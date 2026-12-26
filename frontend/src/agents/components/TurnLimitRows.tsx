import { useId } from 'react';
import { useTranslation } from 'react-i18next';

import { SettingRow } from '@/components/ui/setting-row';
import { Switch } from '@/components/ui/switch';

import {
  SHIPPED_TURN_LIMITS,
  TURN_LIMIT_BOUNDS,
  type TurnLimitDefaults,
  type TurnLimitKey,
  isTurnLimitInvalid,
} from '../turnLimits';
import { LimitInput } from './ContextLimitRows';

type Limit = number | null | undefined;

// Each row's locale keys under `agents.form.advanced`: label, description,
// the field's aria-label and its range error.
const ROW_KEYS: Record<
  TurnLimitKey,
  { label: string; description: string; field: string; range: string }
> = {
  max_tool_rounds: {
    label: 'toolRounds',
    description: 'toolRoundsDescription',
    field: 'toolRoundsCount',
    range: 'toolRoundsRange',
  },
  turn_deadline_seconds: {
    label: 'turnDeadline',
    description: 'turnDeadlineDescription',
    field: 'turnDeadlineSeconds',
    range: 'turnDeadlineRange',
  },
  max_search_calls: {
    label: 'searchCalls',
    description: 'searchCallsDescription',
    field: 'searchCallsCount',
    range: 'searchCallsRange',
  },
};

/** One per-turn limit: a Switch with its number field under it. */
function TurnLimitRow({
  limitKey,
  value,
  start,
  disabled,
  onChange,
}: {
  limitKey: TurnLimitKey;
  value: Limit;
  /** What the switch turns on at: the instance's value. */
  start: number;
  disabled: boolean;
  onChange: (limit: number | null) => void;
}) {
  const { t } = useTranslation();
  const switchId = useId();
  const keys = ROW_KEYS[limitKey];
  const { min, max } = TURN_LIMIT_BOUNDS[limitKey];
  const on = value !== null && value !== undefined;
  return (
    <SettingRow
      label={t(`agents.form.advanced.${keys.label}`)}
      description={t(`agents.form.advanced.${keys.description}`)}
      htmlFor={switchId}
      after={
        <LimitInput
          value={value}
          on={on}
          invalid={isTurnLimitInvalid(limitKey, value)}
          error={t(`agents.form.advanced.${keys.range}`, { min, max })}
          note={null}
          min={min}
          max={max}
          step={1}
          disabled={disabled}
          label={t(`agents.form.advanced.${keys.field}`)}
          placeholder={t('agents.form.placeholders.instanceDefault')}
          onChange={onChange}
        />
      }
    >
      <Switch
        id={switchId}
        checked={on}
        // A cost control, so policy (`edit_policy`) like the usage limits.
        disabled={disabled}
        onCheckedChange={(checked) => onChange(checked ? start : null)}
      />
    </SettingRow>
  );
}

interface TurnLimitRowsProps {
  /** The agent's `config`; each limit is off (null or absent) or a number. */
  values: Partial<Record<TurnLimitKey, Limit>>;
  /** The instance's values (/api/config); the shipped defaults while unknown. */
  defaults: TurnLimitDefaults | null;
  /** Read-only, for a caller without `edit_policy`. */
  disabled?: boolean;
  onChange: (key: TurnLimitKey, limit: number | null) => void;
}

/**
 * The Tool rounds, Tool time limit and Knowledge searches rows of an agent's
 * Advanced settings, built like Context limit and History limit. Off saves
 * null, which keeps the instance's setting; switched on, a row starts from the
 * instance's value, so 0 (no deadline, no search limit) when that is the
 * instance's.
 *
 * Render inside a `SettingRows`.
 */
export default function TurnLimitRows({
  values,
  defaults,
  disabled = false,
  onChange,
}: TurnLimitRowsProps) {
  const starts = defaults ?? SHIPPED_TURN_LIMITS;
  return (
    <>
      {(Object.keys(ROW_KEYS) as TurnLimitKey[]).map((key) => (
        <TurnLimitRow
          key={key}
          limitKey={key}
          value={values[key]}
          start={starts[key]}
          disabled={disabled}
          onChange={(limit) => onChange(key, limit)}
        />
      ))}
    </>
  );
}
