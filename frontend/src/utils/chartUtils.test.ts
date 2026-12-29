import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  barMarksPlugin,
  fadeColor,
  readChartPalette,
  readCssVar,
} from './chartUtils';

const TOKENS = [
  '--chart-1',
  '--chart-2',
  '--chart-3',
  '--chart-4',
  '--chart-5',
  '--chart-6',
  '--chart-7',
  '--chart-8',
  '--chart-other',
  '--border',
  '--muted-foreground',
  '--primary',
];

afterEach(() => {
  TOKENS.forEach((name) => document.body.style.removeProperty(name));
  vi.unstubAllGlobals();
});

describe('readCssVar', () => {
  it('reads the token from body, where the .dark class lives', () => {
    document.body.style.setProperty('--primary', '#976af3');
    expect(readCssVar('--primary', '#7d54d1')).toBe('#976af3');
  });

  it('falls back when the token is not set', () => {
    expect(readCssVar('--not-a-token', '#123456')).toBe('#123456');
  });
});

describe('readChartPalette', () => {
  it('resolves the eight series tokens, Other and the axis chrome', () => {
    const dark = [
      '#8855f1',
      '#60a5fa',
      '#4ade80',
      '#fbbf24',
      '#dc2626',
      '#bdacfa',
      '#45a165',
      '#4e7bb5',
    ];
    dark.forEach((value, i) =>
      document.body.style.setProperty(`--chart-${i + 1}`, value),
    );
    document.body.style.setProperty('--chart-other', '#a1a1a1');
    document.body.style.setProperty('--border', '#44454c');
    document.body.style.setProperty('--muted-foreground', '#a1a1a1');

    const palette = readChartPalette();
    expect(palette.series).toEqual(dark);
    expect(palette.other).toBe('#a1a1a1');
    expect(palette.border).toBe('#44454c');
    expect(palette.mutedForeground).toBe('#a1a1a1');
  });

  it('falls back to the light tokens outside a themed document', () => {
    const palette = readChartPalette();
    expect(palette.series).toEqual([
      '#7d54d1',
      '#2563eb',
      '#079455',
      '#ca8a04',
      '#ef4444',
      '#513c81',
      '#215e3c',
      '#22458f',
    ]);
    expect(palette.other).toBe('#6b6b6b');
    expect(palette.border).toBe('#d9d9d9');
    expect(palette.mutedForeground).toBe('#6b6b6b');
  });
});

describe('fadeColor', () => {
  it('mixes when the browser supports color-mix', () => {
    vi.stubGlobal('CSS', { supports: () => true });
    expect(fadeColor('oklch(0.6 0.2 290)', 80)).toBe(
      'color-mix(in oklch, oklch(0.6 0.2 290) 80%, transparent)',
    );
  });

  it('falls back to an 8-digit hex without color-mix', () => {
    vi.stubGlobal('CSS', { supports: () => false });
    expect(fadeColor('#7d54d1', 80)).toBe('#7d54d1cc');
    expect(fadeColor('#7d54d1', 60)).toBe('#7d54d199');
  });

  it('keeps a non-hex colour as it is without color-mix', () => {
    vi.stubGlobal('CSS', { supports: () => false });
    expect(fadeColor('rgb(1, 2, 3)', 80)).toBe('rgb(1, 2, 3)');
  });
});

/** A chart as the plugin sees it: 10px a unit, bars 20px wide unless said, 40px apart. */
function fakeChart(series: number[][], stacked: boolean, width = 20) {
  const calls: unknown[][] = [];
  const log =
    (name: string) =>
    (...args: unknown[]) =>
      calls.push([name, ...args]);
  const tops: Record<string, number> = {};
  const metas = series.map((values, index) => ({
    index,
    data: values.map((value, i) => {
      const key = `${i}${value < 0}`;
      const from = stacked ? (tops[key] ?? 0) : 0;
      tops[key] = from + value;
      return {
        x: 40 * i + (stacked ? 0 : 20 * index) + 20,
        width,
        base: 200 - from * 10,
        y: 200 - (from + value) * 10,
      };
    }),
  }));
  return {
    calls,
    chart: {
      width: 400,
      ctx: {
        save: log('save'),
        restore: log('restore'),
        clearRect: log('clearRect'),
        strokeText: log('strokeText'),
        fillText: log('fillText'),
        measureText: () => ({ width: 30 }),
      },
      data: { labels: series[0], datasets: series.map((data) => ({ data })) },
      options: { scales: { x: { stacked } } },
      getSortedVisibleDatasetMetas: () => metas,
    },
  };
}

describe('barMarksPlugin', () => {
  const draw = (series: number[][], stacked = true, width = 20) => {
    const { chart, calls } = fakeChart(series, stacked, width);
    barMarksPlugin.afterDatasetsDraw!(
      chart as never,
      {} as never,
      { color: '#171717', font: 'Inter', format: (n: number) => `n${n}` },
      false,
    );
    return {
      gaps: calls.filter(([name]) => name === 'clearRect'),
      labels: calls.filter(([name]) => name === 'fillText'),
    };
  };

  it('cuts a gap between stacked parts, never off the end of a column', () => {
    const { gaps } = draw([
      [3, 5],
      [2, 0],
    ]);
    // Only the first column has two parts; the gap is off the lower one's top.
    expect(gaps).toEqual([['clearRect', 9, 170, 22, 2]]);
  });

  it('cuts the gap of a part below zero at its lower end', () => {
    expect(draw([[-3], [-2]]).gaps).toEqual([['clearRect', 9, 228, 22, 2]]);
  });

  it('leaves a sliver whole and bars side by side alone', () => {
    expect(draw([[0.2], [2]]).gaps).toEqual([]);
    expect(draw([[3], [2]], false).gaps).toEqual([]);
  });

  it('cuts a thinner gap into a narrow column', () => {
    expect(draw([[3], [2]], true, 12).gaps).toEqual([
      ['clearRect', 13, 170, 14, 1],
    ]);
  });

  it('cuts no gaps into columns too narrow for them', () => {
    expect(draw([[3], [2]], true, 4).gaps).toHaveLength(1);
    expect(draw([[3], [2]], true, 3.9).gaps).toEqual([]);
  });

  it("writes the highest column's total above it", () => {
    expect(
      draw([
        [3, 5],
        [2, 4],
      ]).labels,
    ).toEqual([['fillText', 'n9', 60, 104]]);
  });

  it('writes the highest bar when they stand side by side', () => {
    expect(draw([[3], [8]], false).labels).toEqual([
      ['fillText', 'n8', 40, 114],
    ]);
  });

  it('writes no number with nothing to show or parts below zero', () => {
    expect(draw([[0, 0]]).labels).toEqual([]);
    expect(draw([[3], [-2]]).labels).toEqual([]);
  });
});
