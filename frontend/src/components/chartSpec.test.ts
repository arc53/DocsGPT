import { describe, expect, it } from 'vitest';

import { parseChartSpec } from './chartSpec';

const valid = {
  type: 'bar',
  title: 'Revenue',
  labels: ['Q1', 'Q2'],
  datasets: [{ label: '2025', data: [12, 18] }],
  yLabel: 'EUR',
};

describe('parseChartSpec', () => {
  it('accepts a bar spec and normalises its labels to strings', () => {
    const result = parseChartSpec(JSON.stringify({ ...valid, labels: [1, 2] }));
    expect(result).toEqual({
      ok: true,
      spec: { ...valid, labels: ['1', '2'] },
    });
  });

  it('accepts a line spec', () => {
    const result = parseChartSpec(JSON.stringify({ ...valid, type: 'line' }));
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.spec.type).toBe('line');
  });

  it('rejects a body that is not JSON', () => {
    expect(parseChartSpec('type: bar')).toEqual({
      ok: false,
      code: 'invalidJson',
    });
  });

  it('rejects a type other than bar or line', () => {
    expect(parseChartSpec(JSON.stringify({ ...valid, type: 'pie' }))).toEqual({
      ok: false,
      code: 'unsupportedType',
    });
  });

  it('rejects labels that are not a non-empty list of strings or numbers', () => {
    expect(parseChartSpec(JSON.stringify({ ...valid, labels: [] }))).toEqual({
      ok: false,
      code: 'invalidShape',
    });
    expect(
      parseChartSpec(JSON.stringify({ ...valid, labels: [{ a: 1 }] })),
    ).toEqual({ ok: false, code: 'invalidShape' });
  });

  it('rejects a dataset whose data does not match the labels', () => {
    expect(
      parseChartSpec(JSON.stringify({ ...valid, datasets: [{ data: [1] }] })),
    ).toEqual({ ok: false, code: 'dataLengthMismatch' });
  });

  it('rejects data that is not all finite numbers', () => {
    expect(
      parseChartSpec(
        JSON.stringify({
          ...valid,
          datasets: [{ data: [1, '2'] }],
        }),
      ),
    ).toEqual({ ok: false, code: 'invalidShape' });
    expect(
      parseChartSpec(
        JSON.stringify({
          ...valid,
          datasets: [{ data: [1, Number.POSITIVE_INFINITY] }],
        }),
      ),
    ).toEqual({ ok: false, code: 'invalidShape' });
  });

  it('rejects a dataset list that is empty or not a list', () => {
    expect(parseChartSpec(JSON.stringify({ ...valid, datasets: [] }))).toEqual({
      ok: false,
      code: 'invalidShape',
    });
    expect(
      parseChartSpec(JSON.stringify({ ...valid, datasets: 'none' })),
    ).toEqual({ ok: false, code: 'invalidShape' });
  });

  it('rejects a spec with more labels than a thumbnail can draw', () => {
    const labels = Array.from({ length: 201 }, (_, index) => String(index));
    expect(
      parseChartSpec(
        JSON.stringify({
          ...valid,
          labels,
          datasets: [{ data: labels.map(() => 1) }],
        }),
      ),
    ).toEqual({ ok: false, code: 'tooLarge' });
  });

  it('rejects optional text fields that are not strings', () => {
    expect(parseChartSpec(JSON.stringify({ ...valid, title: 4 }))).toEqual({
      ok: false,
      code: 'invalidShape',
    });
    expect(parseChartSpec(JSON.stringify({ ...valid, yLabel: false }))).toEqual(
      { ok: false, code: 'invalidShape' },
    );
  });
});
