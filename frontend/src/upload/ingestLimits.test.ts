import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import { decimalBytes, ingestLimitMessage } from './ingestLimits';

/** Echoes the key and its values, so a test sees both. */
const t = ((key: string, values?: Record<string, unknown>) => {
  const shown = { ...(values ?? {}) };
  delete shown.interpolation;
  return `${key} ${JSON.stringify(shown)}`;
}) as unknown as TFunction;

const ESTIMATE = { files: 4048, bytes: 7_600_000_000, tokens: 84_100_000 };

describe('ingestLimitMessage', () => {
  it('words a selection refused on its estimate with the numbers that show why', () => {
    const message = ingestLimitMessage(t, {
      code: 'too_big_estimated',
      error: 'This selection has about 84M tokens of text (limit 20M)…',
      limit: 20_000_000,
      estimate: ESTIMATE,
    });
    expect(message).toContain('modals.uploadDoc.progress.tooBigEstimated');
    expect(message).toContain('"tokens":"84M"');
    expect(message).toContain('"limit":"20M"');
    expect(message).toContain('"files":"4,048"');
    // Decimal units, as the server's own sentence has them.
    expect(message?.replace(/\s/gu, ' ')).toContain('"size":"7.6 GB"');
  });

  it('reads the cap from a failed event as from a refused request', () => {
    expect(
      ingestLimitMessage(t, {
        reason: 'too_big_estimated',
        limit: 1000,
        estimate: { files: 5, bytes: 200_000, tokens: 50_000 },
      }),
    ).toContain('modals.uploadDoc.progress.tooBigEstimated');
  });

  it.each([
    ['too_many_files', 'tooManyFiles'],
    ['too_many_tokens', 'tooManyTokens'],
  ])('words %s with its limit', (reason, key) => {
    const expected = `modals.uploadDoc.progress.${key} {"limit":"10,000"}`;
    expect(ingestLimitMessage(t, { reason, limit: 10000 })).toBe(expected);
    expect(ingestLimitMessage(t, { code: reason, limit: 10000 })).toBe(
      expected,
    );
  });

  it('names the first of the files that are each too big', () => {
    expect(
      ingestLimitMessage(t, {
        reason: 'nothing_fits',
        limit: 20_000_000,
        file: 'Docs/all-years.pdf',
      }),
    ).toBe(
      'modals.uploadDoc.progress.nothingFits {"file":"Docs/all-years.pdf","limit":"20M"}',
    );
  });

  it('says when some files waited for OCR and the rest are over the limit', () => {
    expect(
      ingestLimitMessage(t, {
        reason: 'nothing_fits',
        limit: 20_000_000,
        file: 'Docs/all-years.pdf',
        ocr: 'budget',
        ocr_files: 2,
      }),
    ).toBe('modals.uploadDoc.progress.nothingFitsOcr {"limit":"20M"}');
  });

  it.each([
    [
      'nothing fitting with no file named',
      { reason: 'nothing_fits', limit: 5 },
    ],
    ['another refusal', { code: 'connection_paused', limit: 5 }],
    ['a cap without its limit', { reason: 'too_many_files' }],
    ['an estimate without tokens', { code: 'too_big_estimated', limit: 5 }],
    ['no body', null],
    ['text', 'too_big_estimated'],
  ])('leaves %s to the caller', (_, data) => {
    expect(ingestLimitMessage(t, data)).toBeNull();
  });
});

describe('decimalBytes', () => {
  // Intl separates the number from its unit with a space of the locale's choosing.
  const spaced = (text: string) => text.replace(/\s/gu, ' ');

  it.each([
    [0, '0 byte'],
    [999, '999 byte'],
    [200_000, '200 kB'],
    [1_500_000, '1.5 MB'],
    [512_000_000, '512 MB'],
    [7_600_000_000, '7.6 GB'],
    [3_000_000_000_000, '3 TB'],
    // The unit is picked on the number as it is shown: never "1,000 kB".
    [999_499, '999 kB'],
    [999_960, '1 MB'],
    [999_950_000, '1 GB'],
    [99_960, '100 kB'],
  ])('words %d bytes in decimal units', (bytes, text) => {
    expect(spaced(decimalBytes(bytes, 'en'))).toBe(text);
  });

  it('follows the language', () => {
    expect(spaced(decimalBytes(7_600_000_000, 'de'))).toBe('7,6 GB');
  });
});
