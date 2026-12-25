import AnalyticsChart from '../settings/AnalyticsChart';
import { fmtNumber, fmtUsd } from './AdminUI';

const compact = (digits: number) => {
  const format = new Intl.NumberFormat(undefined, {
    notation: 'compact',
    maximumFractionDigits: digits,
  });
  return (value: number) => format.format(value);
};
const tokenTick = compact(1);
const dollars = compact(2);
const currencyTick = (value: number) => `$${dollars(value)}`;

type UsageChartProps = {
  data: React.ComponentProps<typeof AnalyticsChart>['data'];
  /** Values are USD rather than token counts. */
  currency?: boolean;
};

/** The shared bar chart, with short numbers on its axis. */
export default function UsageChart({
  data,
  currency = false,
}: UsageChartProps) {
  return (
    <AnalyticsChart
      data={data}
      isStacked
      formatTick={currency ? currencyTick : tokenTick}
      formatValue={currency ? fmtUsd : fmtNumber}
    />
  );
}
