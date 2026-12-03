import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import { formatOcrCost, ocrUsageLine, type SourceOcr } from './ocrUsage';

/** Echoes the key and its values, so a test sees both. */
const t = ((key: string, values?: Record<string, unknown>) => {
  const shown = { ...(values ?? {}) };
  delete shown.interpolation;
  return `${key} ${JSON.stringify(shown)}`;
}) as unknown as TFunction;

const OCR: SourceOcr = {
  pages: 240,
  cost_usd: 0.96,
  last_run_at: '2026-11-27T13:02:00+00:00',
  period_start: '2026-11-01T00:00:00+00:00',
  period_pages: 1240,
  period_cost_usd: 4.96,
};

describe('ocrUsageLine', () => {
  it("shows the period's pages and what they cost", () => {
    const line = ocrUsageLine(t, OCR) ?? '';
    expect(line).toContain('settings.sources.ocrUsage');
    // The count picks the plural; the formatted number is what is shown.
    expect(line).toContain('"count":1240');
    expect(line).toContain('"pages":"1,240"');
    expect(line).toContain('"cost":"$4.96"');
    expect(line).toMatch(/"date":"[^"]*2026[^"]*"/);
  });

  it.each([
    ['a source never billed', null],
    ['no totals', undefined],
    ['a period with no pages yet', { ...OCR, period_pages: 0 }],
  ])('shows nothing for %s', (_, ocr) => {
    expect(ocrUsageLine(t, ocr)).toBeNull();
  });
});

describe('formatOcrCost', () => {
  it.each([
    [4.96, '$4.96'],
    [132, '$132.00'],
    [0.012, '$0.012'],
    [0.0000405, '$0.00'],
    [0.0041, '$0.0041'],
    [0, '$0.00'],
  ])('formats %d', (usd, text) => {
    expect(formatOcrCost(usd, 'en')).toBe(text);
  });
});
