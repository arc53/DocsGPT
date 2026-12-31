import {
  BarElement,
  CategoryScale,
  Chart as ChartJS,
  LinearScale,
  Tooltip,
} from 'chart.js';
import { useMemo, useState, type CSSProperties } from 'react';
import { Bar } from 'react-chartjs-2';

import { cn, focusRing } from '@/lib/utils';

import {
  barMarksPlugin,
  fadeColor,
  useChartPalette,
} from '../utils/chartUtils';
import { formatCount } from '../utils/dateTimeUtils';

import type { ScriptableScaleContext, TooltipModel } from 'chart.js';

ChartJS.register(CategoryScale, LinearScale, BarElement, Tooltip);

const PLUGINS = [barMarksPlugin];

type AnalyticsChartProps = {
  data: {
    labels: string[];
    datasets: { label: string; data: number[]; backgroundColor: string }[];
  };
  isStacked: boolean;
  /** Off when the caller names the series itself. */
  legend?: boolean;
  /** The series are the groups of a "Group by": also a single one is named. */
  grouped?: boolean;
  /** A value in the tooltip and on the highest column; a count by default. */
  formatValue?: (value: number) => string;
  /** A number on the axis; without one the axis has whole counts only. */
  formatTick?: (value: number) => string;
  /** A line under the tooltip of the column at this index. */
  tooltipFooter?: (index: number) => string;
  /** The x labels are names, which turn where they don't fit, not dates. */
  turnLabels?: boolean;
  /**
   * Series drawn below zero (negative values) read as counts too: the y axis
   * shows absolute values and the zero line is drawn in the tick colour.
   */
  diverging?: boolean;
};

/** The column under the pointer, and where its tooltip stands in the plot. */
type Tip = {
  index: number;
  left: string;
  right: string;
  /** The width it may take. */
  room: string;
  /** How far down the plot, and up by that share of its own height. */
  down: string;
};

/** A tooltip beside its column, on the side with more room, never outside the plot. */
function placeTip(chart: ChartJS, tooltip: TooltipModel<'bar'>): Tip | null {
  const point = tooltip.dataPoints?.[0];
  if (tooltip.opacity === 0 || !point) return null;
  const { width } = point.element as unknown as { width: number };
  const away = Math.min(width / 2, 24) + 8;
  const down = Math.min(1, Math.max(0, tooltip.caretY / chart.height));
  const { caretX } = tooltip;
  const isLeft = caretX < chart.width / 2;
  return {
    index: point.dataIndex,
    left: isLeft ? `${caretX + away}px` : 'auto',
    right: isLeft ? 'auto' : `${chart.width - caretX + away}px`,
    room: `${Math.max(caretX, chart.width - caretX) - away}px`,
    down: `${down * 100}%`,
  };
}

/**
 * The bar chart of Analytics, Insights and Admin usage, with its legend and
 * its tooltip. It fills the height its flex column leaves it.
 */
export default function AnalyticsChart({
  data,
  isStacked,
  legend = true,
  grouped = false,
  formatValue = formatCount,
  formatTick,
  tooltipFooter,
  turnLabels = false,
  diverging = false,
}: AnalyticsChartProps) {
  const palette = useChartPalette();
  // The ids of the series switched off in the legend.
  const [hidden, setHidden] = useState<string[]>([]);
  const [tip, setTip] = useState<Tip | null>(null);

  // Kept between renders, or every move of the tooltip would redraw the canvas.
  const options = useMemo(
    () => ({
      responsive: true,
      maintainAspectRatio: false,
      font: { family: palette.font, size: 12 },
      // Room for the number on the highest column.
      layout: { padding: { top: 18 } },
      interaction: { mode: 'index' as const, intersect: false },
      plugins: {
        tooltip: {
          enabled: false,
          external: (context: {
            chart: ChartJS;
            tooltip: TooltipModel<'bar'>;
          }) => setTip(placeTip(context.chart, context.tooltip)),
        },
        barMarks: {
          color: palette.foreground,
          font: palette.font,
          format: formatValue,
        },
      },
      scales: {
        x: {
          stacked: isStacked,
          grid: { display: false },
          border: { display: false },
          ticks: {
            maxTicksLimit: 8,
            maxRotation: turnLabels ? 50 : 0,
            color: palette.mutedForeground,
          },
        },
        y: {
          stacked: isStacked,
          grid: {
            lineWidth: 1,
            drawTicks: false,
            color: (context: ScriptableScaleContext) => {
              if (context.tick?.value !== 0)
                return fadeColor(palette.border, 60);
              return diverging ? palette.mutedForeground : palette.border;
            },
          },
          border: { display: false },
          ticks: {
            maxTicksLimit: 6,
            padding: 8,
            color: palette.mutedForeground,
            // Insight counts are sums of probabilities: whole steps only.
            ...(formatTick ? {} : { precision: 0 }),
            callback: (value: number | string) =>
              (formatTick ?? formatCount)(Math.abs(Number(value))),
          },
        },
      },
    }),
    [palette, isStacked, formatValue, formatTick, turnLabels, diverging],
  );
  const drawn = useMemo(
    () => ({
      labels: data.labels,
      datasets: data.datasets.map((dataset, position) => {
        // The name alone isn't unique: an agent may be called "Other" too.
        const id = `${position} ${dataset.label}`;
        return {
          ...dataset,
          id,
          hidden: hidden.includes(id),
          hoverBackgroundColor: fadeColor(dataset.backgroundColor, 80),
        };
      }),
    }),
    [data, hidden],
  );

  const many = data.datasets.length > 1;
  const shown = drawn.datasets.filter((dataset) => !dataset.hidden);
  const index = tip?.index ?? -1;
  const nonZero = shown.filter((dataset) => dataset.data[index]);
  return (
    <div className="flex flex-1 flex-col">
      {legend && (many || grouped) && (
        <ul
          role="list"
          className="text-muted-foreground mb-1 flex flex-wrap gap-x-3.5 text-xs"
        >
          {drawn.datasets.map((dataset) => (
            <li key={dataset.id} className="max-w-full">
              <button
                type="button"
                aria-pressed={!dataset.hidden}
                onClick={() =>
                  setHidden((ids) =>
                    dataset.hidden
                      ? ids.filter((id) => id !== dataset.id)
                      : [...ids, dataset.id],
                  )
                }
                className={cn(
                  'flex h-6 max-w-full items-center gap-1.5 rounded-sm outline-none',
                  focusRing,
                  dataset.hidden && 'line-through opacity-60',
                )}
              >
                <span
                  aria-hidden="true"
                  className="size-2 shrink-0 rounded-full bg-(--series)"
                  style={
                    { '--series': dataset.backgroundColor } as CSSProperties
                  }
                />
                <span className="truncate" title={dataset.label}>
                  {dataset.label}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="relative min-h-[215px] flex-1">
        {/* Out of flow: a canvas in flow never lets its box shrink again. */}
        <div className="absolute inset-0">
          <Bar
            options={options}
            plugins={PLUGINS}
            data={drawn}
            datasetIdKey="id"
          />
        </div>
        {tip && (
          <div
            data-slot="chart-tooltip"
            className="bg-popover text-popover-foreground pointer-events-none absolute top-(--tip-down) right-(--tip-right) left-(--tip-left) z-10 max-w-(--tip-room) -translate-y-(--tip-down) rounded-lg border px-2.5 py-2 text-xs"
            style={
              {
                '--tip-left': tip.left,
                '--tip-right': tip.right,
                '--tip-room': tip.room,
                '--tip-down': tip.down,
              } as CSSProperties
            }
          >
            <p className="font-medium">{data.labels[index]}</p>
            {(nonZero.length ? nonZero : shown).map((dataset) => (
              <p key={dataset.id} className="flex items-baseline gap-1.5">
                {many && (
                  <span
                    className="size-2 shrink-0 rounded-full bg-(--series)"
                    style={
                      { '--series': dataset.backgroundColor } as CSSProperties
                    }
                  />
                )}
                <span className="text-muted-foreground truncate">
                  {dataset.label}
                </span>
                <span className="ml-auto pl-3 font-medium whitespace-nowrap tabular-nums">
                  {formatValue(Math.abs(dataset.data[index]))}
                </span>
              </p>
            ))}
            {tooltipFooter && (
              <p className="text-muted-foreground">{tooltipFooter(index)}</p>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
