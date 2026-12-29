import { useTranslation } from 'react-i18next';

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';

/**
 * The analytics windows (`filter_option`), shortest first, their labels and
 * their length in days.
 */
const TIME_FILTERS = [
  ['last_hour', 'hour', 1 / 24],
  ['last_24_hour', 'last24Hours', 1],
  ['last_7_days', 'last7Days', 7],
  ['last_15_days', 'last15Days', 15],
  ['last_30_days', 'last30Days', 30],
  ['last_90_days', 'last90Days', 90],
] as const;

export type TimeFilter = (typeof TIME_FILTERS)[number][0];

export const DEFAULT_TIME_FILTER: TimeFilter = 'last_30_days';

export type TimeFilterKey = (typeof TIME_FILTERS)[number][1];

/** A window's key (`last30Days`), for copy that names it; an unknown one reads as the default. */
export function timeFilterKey(option: string): TimeFilterKey {
  const known =
    TIME_FILTERS.find(([value]) => value === option) ??
    TIME_FILTERS.find(([value]) => value === DEFAULT_TIME_FILTER)!;
  return known[1];
}

/**
 * The window select of Analytics and Insights. `maxDays` leaves out the
 * windows longer than that (Insights: the days its labels are kept), except
 * the one picked.
 */
export default function TimeFilterSelect({
  value,
  onChange,
  maxDays,
}: {
  value: TimeFilter;
  onChange: (value: TimeFilter) => void;
  maxDays?: number;
}) {
  const { t } = useTranslation();
  const offered = TIME_FILTERS.filter(
    ([option, , days]) =>
      maxDays === undefined || days <= maxDays || option === value,
  );
  return (
    <Select
      value={value}
      onValueChange={(next) => {
        const known = TIME_FILTERS.find(([option]) => option === next);
        if (known) onChange(known[0]);
      }}
    >
      <SelectTrigger
        className="min-w-[125px]"
        size="field"
        shape="pill"
        aria-label={t('activity.history.periodFilter')}
      >
        <SelectValue placeholder={t('settings.analytics.filterPlaceholder')} />
      </SelectTrigger>
      <SelectContent fit>
        {offered.map(([option, key]) => (
          <SelectItem key={option} value={option}>
            {t(`settings.analytics.filterOptions.${key}`)}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}
