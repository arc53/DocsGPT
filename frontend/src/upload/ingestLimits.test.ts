import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import { ingestLimitMessage } from './ingestLimits';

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
    expect(message).toContain('"size":"7.1 GB"');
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

  it.each([
    ['another refusal', { code: 'connection_paused', limit: 5 }],
    ['a cap without its limit', { reason: 'too_many_files' }],
    ['an estimate without tokens', { code: 'too_big_estimated', limit: 5 }],
    ['no body', null],
    ['text', 'too_big_estimated'],
  ])('leaves %s to the caller', (_, data) => {
    expect(ingestLimitMessage(t, data)).toBeNull();
  });
});
