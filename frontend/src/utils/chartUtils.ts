import { useEffect, useMemo, useState } from 'react';

import type { Plugin } from 'chart.js';

/**
 * Resolve a CSS custom property to a concrete colour string.
 *
 * Chart.js and other canvas renderers can't consume Tailwind classes or CSS
 * variables directly, so read the resolved value at render time and pass that
 * concrete string. Falls back when running outside a browser (SSR / tests).
 *
 * @param name The custom property, e.g. `--primary`.
 * @param fallback Returned when the property is unset or there is no DOM.
 * @returns The resolved value, trimmed.
 */
export function readCssVar(name: string, fallback: string): string {
  if (typeof window === 'undefined') return fallback;
  // The `.dark` class lives on document.body (see useDarkTheme), so query
  // body — querying documentElement would always resolve the :root value.
  const value = getComputedStyle(document.body).getPropertyValue(name).trim();
  return value || fallback;
}

/**
 * The same colour, less opaque: a bar's hover fill, a quiet grid line.
 *
 * `color-mix()` accepts any CSS colour string (hex, `oklch()`, ...), which the
 * theme tokens are. Canvas `fillStyle` parses it in current engines. Where the
 * browser doesn't support `color-mix()`, a 6-digit hex gets an alpha pair and
 * anything else keeps its base colour, so the canvas never receives a string
 * it would silently ignore.
 *
 * @param color A resolved CSS colour.
 * @param percent How much of the colour stays.
 * @returns A colour string the canvas accepts.
 */
export function fadeColor(color: string, percent: number): string {
  const mixed = `color-mix(in oklch, ${color} ${percent}%, transparent)`;
  if (typeof CSS !== 'undefined' && CSS.supports?.('color', mixed)) {
    return mixed;
  }
  const alpha = Math.round(percent * 2.55).toString(16);
  return /^#[0-9a-f]{6}$/i.test(color) ? `${color}${alpha}` : color;
}

/**
 * Data-series tokens (DESIGN.md: `chart-1`..`chart-8`, data series only).
 * Fallbacks are the light-theme values from src/index.css.
 */
export const SERIES_TOKENS: [string, string][] = [
  ['--chart-1', '#7d54d1'],
  ['--chart-2', '#2563eb'],
  ['--chart-3', '#079455'],
  ['--chart-4', '#ca8a04'],
  ['--chart-5', '#ef4444'],
  ['--chart-6', '#513c81'],
  ['--chart-7', '#215e3c'],
  ['--chart-8', '#22458f'],
];

export type ChartPalette = {
  primary: string;
  series: string[];
  /** The sum of every series past the eight. */
  other: string;
  success: string;
  warning: string;
  destructive: string;
  info: string;
  /** Grid lines. */
  border: string;
  /** A number written on the chart. */
  foreground: string;
  /** Tick labels. */
  mutedForeground: string;
  /** The app font. */
  font: string;
};

/**
 * Resolve every colour the charts use from the current theme tokens.
 *
 * @returns Concrete strings for the canvas: brand, the eight series colours
 *   and Other, the status colours, and the axis chrome with its font.
 */
export function readChartPalette(): ChartPalette {
  return {
    primary: readCssVar('--primary', '#7d54d1'),
    series: SERIES_TOKENS.map(([name, fallback]) => readCssVar(name, fallback)),
    other: readCssVar('--chart-other', '#6b6b6b'),
    success: readCssVar('--success', '#079455'),
    warning: readCssVar('--warning', '#ca8a04'),
    destructive: readCssVar('--destructive', '#ef4444'),
    info: readCssVar('--info', '#2563eb'),
    border: readCssVar('--border', '#d9d9d9'),
    foreground: readCssVar('--foreground', '#171717'),
    mutedForeground: readCssVar('--muted-foreground', '#6b6b6b'),
    font: readCssVar('--font-sans', 'sans-serif'),
  };
}

/**
 * Count theme changes, for canvases that must re-read their colours.
 *
 * Each useDarkTheme() call keeps its own state and applies the `.dark` class
 * in an effect, so a flip of `isDarkTheme` alone can be read before the class
 * lands, and a toggle made elsewhere never reaches the component. Watching the
 * body class catches the moment the tokens really change, either way.
 *
 * @returns A number that increments whenever the body class changes.
 */
export function useThemeVersion(): number {
  const [version, setVersion] = useState(0);
  useEffect(() => {
    const observer = new MutationObserver(() =>
      setVersion((current) => current + 1),
    );
    observer.observe(document.body, {
      attributes: true,
      attributeFilter: ['class'],
    });
    return () => observer.disconnect();
  }, []);
  return version;
}

/**
 * The chart palette for the current theme, re-read on every theme change.
 *
 * @returns The resolved {@link ChartPalette}.
 */
export function useChartPalette(): ChartPalette {
  const themeVersion = useThemeVersion();
  // themeVersion is not used inside the factory: it only signals a change.
  return useMemo(() => readChartPalette(), [themeVersion]);
}

/** The gap between the parts of a stacked column, in px. */
const STACK_GAP = 2;
/** Columns under this width (30 days in half a page) get a gap of 1px. */
const WIDE_COLUMN = 16;
/** Narrower columns (90 days on a phone) have no gaps: they'd be all gap. */
const MIN_GAP_WIDTH = 4;

type BarMarksOptions = {
  color: string;
  font: string;
  format: (value: number) => string;
};

/**
 * What the bar charts draw over their bars: a gap between the parts of a
 * stacked column, and the number of the highest column (of the highest bar,
 * when they stand side by side). A chart with parts below zero gets no
 * number: a sum of both has no place on the drawing. The gap and the rim
 * around the number are cut out of the drawing, so they show whatever
 * surface the chart is on.
 */
export const barMarksPlugin: Plugin<'bar', BarMarksOptions> & {
  descriptors: { _scriptable: false };
} = {
  id: 'barMarks',
  // `format` is a function to call, not an option to resolve per context.
  descriptors: { _scriptable: false },
  afterDatasetsDraw(chart, _args, { color, font, format }) {
    const { ctx } = chart;
    const stacked = chart.options.scales?.x?.stacked;
    const metas = chart.getSortedVisibleDatasetMetas();
    const columns = (chart.data.labels ?? []).map((_, i) =>
      metas.map((meta) => ({
        value: Number(chart.data.datasets[meta.index].data[i]) || 0,
        bar: meta.data[i] as unknown as Record<
          'x' | 'y' | 'base' | 'width',
          number
        >,
      })),
    );

    if (stacked) {
      for (const column of columns) {
        for (const sign of [1, -1]) {
          const parts = column.filter(({ value }) => value * sign > 0);
          // The last part ends the column, so nothing is cut off it.
          for (const { bar } of parts.slice(0, -1)) {
            if (bar.width < MIN_GAP_WIDTH) continue;
            if (Math.abs(bar.base - bar.y) <= STACK_GAP + 1) continue;
            const gap = bar.width < WIDE_COLUMN ? 1 : STACK_GAP;
            ctx.clearRect(
              bar.x - bar.width / 2 - 1,
              sign > 0 ? bar.y : bar.y - gap,
              bar.width + 2,
              gap,
            );
          }
        }
      }
    }

    if (columns.flat().some(({ value }) => value < 0)) return;
    const highest = (stacked ? columns : columns.flat().map((bar) => [bar]))
      .map((parts) => ({
        value: parts.reduce((sum, { value }) => sum + value, 0),
        x: parts[0]?.bar.x,
        y: Math.min(...parts.map(({ bar }) => bar.y)),
      }))
      .reduce((best, column) => (column.value > best.value ? column : best), {
        value: 0,
        x: 0,
        y: 0,
      });
    if (!highest.value) return;
    const text = format(highest.value);
    ctx.save();
    ctx.font = `500 12px ${font}`;
    ctx.textAlign = 'center';
    const half = ctx.measureText(text).width / 2;
    const x = Math.min(Math.max(highest.x, half), chart.width - half);
    ctx.lineWidth = 4;
    ctx.lineJoin = 'round';
    ctx.globalCompositeOperation = 'destination-out';
    ctx.strokeText(text, x, highest.y - 6);
    ctx.globalCompositeOperation = 'source-over';
    ctx.fillStyle = color;
    ctx.fillText(text, x, highest.y - 6);
    ctx.restore();
  },
};
