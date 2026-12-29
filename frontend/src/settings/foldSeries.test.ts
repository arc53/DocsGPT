import { describe, expect, it } from 'vitest';

import { foldSeries, OTHER_SERIES_KEY } from './foldSeries';

type Entries = [string, Record<string, number>][];

const day = (a: number, b: number) => ({ '2026-09-22': a, '2026-09-23': b });
/** `count` series of the same size, named `big1` and on. */
const big = (count: number, values: Entries[0][1] = day(50, 50)): Entries =>
  Array.from({ length: count }, (_, i) => [`big${i + 1}`, values]);

describe('foldSeries', () => {
  it('keeps eight or fewer series as they are, in order', () => {
    const entries: Entries = [['small', day(1, 1)], ...big(7)];
    expect(foldSeries(entries)).toEqual(entries);
  });

  it('keeps the eight largest series and sums the rest into Other', () => {
    const folded = foldSeries([
      ['a', day(1, 0)],
      ...big(8),
      ['b', day(2, 3)],
      ['c', day(4, 1)],
    ]);
    expect(folded.map(([key]) => key)).toEqual([
      ...big(8).map(([key]) => key),
      OTHER_SERIES_KEY,
    ]);
    // a + b + c, per day.
    expect(folded[8][1]).toEqual({ '2026-09-22': 7, '2026-09-23': 4 });
  });

  it('treats a missing day in a folded series as zero', () => {
    const folded = foldSeries([
      ...big(8),
      ['a', { '2026-09-22': 1 }],
      ['b', day(2, 2)],
    ]);
    expect(folded[8][1]).toEqual({ '2026-09-22': 3, '2026-09-23': 2 });
  });

  it('lists Other buckets in the first series order, which the axis uses', () => {
    const folded = foldSeries([
      ...big(8, { d1: 9, d2: 9, d3: 9 }),
      ['a', { d3: 1, d1: 2 }],
      ['b', { d2: 4 }],
    ]);
    expect(Object.keys(folded[8][1])).toEqual(['d1', 'd2', 'd3']);
  });
});
