import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import type { Doc } from '../models/misc';
import { sourceSyncPausedText } from './sourceSyncPause';
import { sourceStatusLine } from './sourceStatus';

/** Echoes the key and its values, so a test sees both. */
const t = ((key: string, values?: Record<string, unknown>) => {
  const shown = { ...(values ?? {}) };
  delete shown.interpolation;
  return `${key} ${JSON.stringify(shown)}`;
}) as unknown as TFunction;

const doc = (over: Partial<Doc> = {}): Doc =>
  ({ id: 's-1', name: 'Drive', ...over }) as Doc;

const PARTIAL = {
  state: 'partial' as const,
  indexed_files: 3120,
  total_files: 4048,
  skipped_files: 928,
  indexed_tokens: 19_900_000,
  limit: 20_000_000,
  at: '2026-11-27T18:24:00+00:00',
};
const SKIPPED = {
  reason: 'budget',
  files: 214,
  since: '2026-11-20T00:00:00+00:00',
};

describe('a sync paused after failures', () => {
  it('says the selection is too big, with the estimate and the limit', () => {
    const line = sourceSyncPausedText(t, {
      reason: 'too_big_estimated',
      since: '2026-11-27T18:24:00+00:00',
      detail: { tokens: 84_100_000, limit: 20_000_000, files: 4048 },
    });
    expect(line).toContain('settings.sources.syncPaused.tooBigEstimated');
    expect(line).toContain('"tokens":"84M"');
    expect(line).toContain('"limit":"20M"');
  });

  it.each([
    ['too_many_files', 'tooManyFiles', { limit: 10_000 }, '"limit":"10,000"'],
    [
      'too_many_tokens',
      'tooManyTokens',
      { limit: 20_000_000 },
      '"limit":"20M"',
    ],
    [
      'nothing_fits',
      'nothingFitsFile',
      { limit: 1_000_000, file: 'Docs/big.pdf' },
      '"file":"Docs/big.pdf"',
    ],
    ['nothing_fits', 'nothingFits', { limit: 1_000_000 }, '"limit":"1M"'],
    [
      'nothing_fits',
      'nothingFitsOcr',
      { limit: 1_000_000, file: 'Docs/big.pdf', ocr: 'budget', ocr_files: 1 },
      '"limit":"1M"',
    ],
    ['ocr_refused', 'ocrBudget', { ocr: 'budget' }, '{}'],
    ['ocr_refused', 'ocrNoPayer', { ocr: 'no_payer' }, '{}'],
    ['ocr_refused', 'ocrOff', { ocr: 'off' }, '{}'],
    [
      'repeated_failures',
      'repeatedFailures',
      { count: 3, error: '503' },
      '"count":3',
    ],
  ])('words %s as %s', (reason, key, detail, shown) => {
    const line = sourceSyncPausedText(t, { reason, since: null, detail });
    expect(line).toContain(`settings.sources.syncPaused.${key} `);
    expect(line).toContain(shown);
  });

  it('says when a source paused for repeated failures is tried again', () => {
    // Its first scheduled sync after the wait: for a weekly source, days
    // after a one-day wait is over.
    const line = sourceSyncPausedText(
      t,
      {
        reason: 'repeated_failures',
        since: '2026-11-30T13:02:00+00:00',
        detail: { count: 3, retry_at: '2026-12-05T09:30:00+00:00' },
      },
      { language: 'en' },
    );
    expect(line).toContain('settings.sources.syncPaused.repeatedFailuresUntil');
    expect(line).toContain('"count":3');
    expect(line).toMatch(/"date":"(5 Dec|Dec 5)[^"]*"/);
  });

  it('still reads a pause it has no numbers for', () => {
    expect(
      sourceSyncPausedText(t, { reason: 'too_big_estimated', since: null }),
    ).toContain('settings.sources.syncPaused.other');
  });

  it('leaves the pauses for want of a payer as they were', () => {
    expect(
      sourceSyncPausedText(t, { reason: 'sync_no_payer', since: null }),
    ).toContain('settings.sources.syncPaused.noPayer');
  });
});

describe('sourceStatusLine', () => {
  it('says how much of a partly indexed source is in, and how to get the rest', () => {
    const status = sourceStatusLine(t, doc({ ingest_limit: PARTIAL }));
    expect(status?.kind).toBe('partial');
    expect(status?.text).toContain('settings.sources.status.partial');
    expect(status?.text).toContain('"indexed":"3,120"');
    expect(status?.text).toContain('"total":"4,048"');
    expect(status?.text).toContain('"limit":"20M"');
    expect(status?.hint).toContain('settings.sources.status.partialHint');
  });

  it('counts the files waiting for OCR and says why', () => {
    const status = sourceStatusLine(t, doc({ ocr_skipped: SKIPPED }));
    expect(status?.kind).toBe('ocrSkipped');
    expect(status?.text).toContain('settings.sources.status.ocrSkippedBudget');
    expect(status?.text).toContain('"count":214');
    expect(status?.text).toContain('"files":"214"');
    const unpaid = sourceStatusLine(
      t,
      doc({ ocr_skipped: { ...SKIPPED, reason: 'no_payer', files: 1 } }),
    );
    expect(unpaid?.text).toContain('settings.sources.status.ocrSkippedNoPayer');
  });

  it('says OCR is off for the source, not that a quota ran out', () => {
    const status = sourceStatusLine(
      t,
      doc({ ocr_skipped: { ...SKIPPED, reason: 'off', files: 12 } }),
    );
    expect(status?.kind).toBe('ocrSkipped');
    expect(status?.text).toContain('settings.sources.status.ocrSkippedOff');
    expect(status?.hint).toContain('settings.sources.status.ocrSkippedOffHint');
  });

  it('shows the worst state only: partial before skipped OCR', () => {
    const status = sourceStatusLine(
      t,
      doc({ ingest_limit: PARTIAL, ocr_skipped: SKIPPED }),
    );
    expect(status?.kind).toBe('partial');
  });

  it.each([
    ['a source that fits', {}],
    ['no states', { ingest_limit: null, ocr_skipped: null }],
    ['no file waiting', { ocr_skipped: { ...SKIPPED, files: 0 } }],
  ])('shows nothing for %s', (_, over) => {
    expect(sourceStatusLine(t, doc(over as Partial<Doc>))).toBeNull();
  });
});
