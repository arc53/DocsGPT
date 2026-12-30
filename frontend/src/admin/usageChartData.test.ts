import { describe, expect, it } from 'vitest';

import {
  buildUsageChart,
  cacheHitRate,
  type UsageBucket,
} from './usageChartData';

const palette = {
  series: ['c1', 'c2', 'c3', 'c4', 'c5', 'c6', 'c7', 'c8'],
  other: 'grey',
};

const bucket = (overrides: Partial<UsageBucket>): UsageBucket => ({
  bucket: '2026-01-01',
  prompt_tokens: 100,
  generated_tokens: 20,
  cost: 1,
  cached_tokens: null,
  cache_eligible_prompt_tokens: 0,
  ...overrides,
});

describe('buildUsageChart', () => {
  it('splits prompt and generated tokens when ungrouped', () => {
    const chart = buildUsageChart([bucket({})], 'none', 'tokens', palette);
    expect(chart.datasets.map((d) => d.label)).toEqual(['Prompt', 'Generated']);
    expect(chart.datasets[0].data).toEqual([100]);
  });

  it('plots a single series for cost', () => {
    const chart = buildUsageChart(
      [bucket({ cost: 2.5 })],
      'none',
      'cost',
      palette,
    );
    expect(chart.datasets).toHaveLength(1);
    expect(chart.datasets[0].data).toEqual([2.5]);
  });

  it('gives each group its own dataset', () => {
    const chart = buildUsageChart(
      [
        bucket({ group_key: 'gpt-a' }),
        bucket({ group_key: 'gpt-b', prompt_tokens: 5, generated_tokens: 5 }),
      ],
      'model',
      'tokens',
      palette,
    );
    expect(chart.datasets.map((d) => d.label)).toEqual(['gpt-a', 'gpt-b']);
    expect(chart.datasets[1].data).toEqual([10]);
  });

  it('pads a group that is missing a bucket so the axes stay aligned', () => {
    const chart = buildUsageChart(
      [
        bucket({ bucket: '2026-01-01', group_key: 'a' }),
        bucket({ bucket: '2026-01-02', group_key: 'b' }),
      ],
      'model',
      'tokens',
      palette,
    );
    expect(chart.labels).toHaveLength(2);
    // 'a' has no row on the second day: a zero, not a shifted bar.
    expect(chart.datasets[0].data).toEqual([120, 0]);
    expect(chart.datasets[1].data).toEqual([0, 120]);
  });

  it('labels a group with no key rather than dropping the row', () => {
    const chart = buildUsageChart([bucket({})], 'model', 'tokens', palette);
    expect(chart.datasets[0].label).toBe('unknown');
  });

  it('draws prompt in chart-1 and generated in chart-2', () => {
    const chart = buildUsageChart([bucket({})], 'none', 'tokens', palette);
    expect(chart.datasets.map((d) => d.backgroundColor)).toEqual(['c1', 'c2']);
  });

  it('folds more than eight groups into eight colours and a grey Other', () => {
    const keys = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i', 'j'];
    const chart = buildUsageChart(
      // 'a' and 'j' are the two smallest.
      keys.map((key, i) =>
        bucket({ group_key: key, prompt_tokens: i === 0 ? 1 : 100 - i * 10 }),
      ),
      'model',
      'tokens',
      palette,
    );
    expect(chart.datasets.map((d) => d.label)).toEqual([
      ...keys.slice(1, 9),
      'Other',
    ]);
    expect(chart.datasets.map((d) => d.backgroundColor)).toEqual([
      ...palette.series,
      'grey',
    ]);
    // Other sums a and j (prompt 1 and 10, plus 20 generated each).
    expect(chart.datasets[8].data).toEqual([1 + 10 + 40]);
  });

  it('handles an empty series', () => {
    const chart = buildUsageChart([], 'model', 'cost', palette);
    expect(chart.labels).toEqual([]);
    expect(chart.datasets).toEqual([]);
  });
});

describe('cacheHitRate', () => {
  it('is unknown when no provider reported cache bins', () => {
    expect(cacheHitRate([bucket({ cached_tokens: null })])).toBeNull();
  });

  it('is unknown for an empty series', () => {
    expect(cacheHitRate([])).toBeNull();
  });

  it('divides by the prompt tokens of the reporting calls only', () => {
    // One bucket is one day, and a day mixes calls whose provider reported a
    // cache breakdown with calls whose provider did not. 50/100, not 50/200.
    const rate = cacheHitRate([
      bucket({
        prompt_tokens: 200,
        cached_tokens: 50,
        cache_eligible_prompt_tokens: 100,
      }),
    ]);
    expect(rate).toBeCloseTo(50);
  });

  it('sums across buckets', () => {
    const rate = cacheHitRate([
      bucket({
        prompt_tokens: 100,
        cached_tokens: 10,
        cache_eligible_prompt_tokens: 100,
      }),
      bucket({
        prompt_tokens: 100,
        cached_tokens: 30,
        cache_eligible_prompt_tokens: 100,
      }),
    ]);
    expect(rate).toBeCloseTo(20);
  });

  it('avoids dividing by zero eligible tokens', () => {
    expect(
      cacheHitRate([
        bucket({ prompt_tokens: 500, cache_eligible_prompt_tokens: 0 }),
      ]),
    ).toBeNull();
  });
});
