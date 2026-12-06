import type { TFunction } from 'i18next';

import {
  documentTypeLabel,
  fetchLevel,
  mediaTypeLabel,
  parseSeconds,
  versionLabel,
  warningText,
} from './documentDetails';

const t = ((key: string, opts?: Record<string, unknown>) =>
  opts ? `${key} ${JSON.stringify(opts)}` : key) as unknown as TFunction;

describe('documentDetails', () => {
  it.each([
    ['application/pdf', 'PDF'],
    ['application/pdf; charset=binary', 'PDF'],
    ['application/vnd.google-apps.document', 'Google Docs'],
    ['docx', 'DOCX'],
    ['.md', 'MD'],
    ['image/png', 'PNG'],
    ['application/x-unknown', 'application/x-unknown'],
    ['', null],
    [null, null],
  ])('names the media type %s as %s', (value, label) => {
    expect(mediaTypeLabel(value)).toBe(label);
  });

  it('says what an exported copy was exported as', () => {
    expect(
      documentTypeLabel(
        t,
        'application/vnd.google-apps.document',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      ),
    ).toBe(
      'settings.sources.documentDetails.exportedAs {"type":"Google Docs","format":"DOCX","interpolation":{"escapeValue":false}}',
    );
    expect(documentTypeLabel(t, 'application/pdf', 'pdf')).toBe('PDF');
    expect(documentTypeLabel(t, null, 'pdf')).toBe('PDF');
  });

  it.each([
    // Drive's version is its modified time: shown once, as Modified.
    ['2026-11-14T16:02:00.000Z', '2026-11-14T16:02:00+00:00', null],
    ['2026-11-14T16:02:00.000Z', null, null],
    ['0123456789abcdef0123456789abcdef01234567', null, '0123456'],
    [
      '"9b2cf535f27731c974343645a3985328"',
      null,
      '9b2cf535f27731c974343645a3985328',
    ],
    ['v12', null, 'v12'],
    ['', null, null],
  ])('shows version %s (modified %s) as %s', (version, modified, label) => {
    expect(versionLabel(version, modified)).toBe(label);
  });

  it('words a known warning code and keeps the text of any other', () => {
    expect(
      warningText(t, {
        code: 'pdf_fonts_without_tounicode',
        count: 2,
        message: 'raw',
      }),
    ).toBe(
      'settings.sources.documentDetails.warnings.fontsWithoutUnicode {"count":2}',
    );
    expect(warningText(t, { code: 'later_code', message: 'raw' })).toBe('raw');
    expect(warningText(t, { code: null, message: 'raw' })).toBe('raw');
  });

  it('rounds a parse time to tenths under a minute', () => {
    expect(parseSeconds(4210)).toBe(4.2);
    expect(parseSeconds(125_400)).toBe(125);
    expect(parseSeconds(undefined)).toBeNull();
  });

  it('warns from five failed fetches and retries below', () => {
    expect(fetchLevel({ failures: 6, stale: true })).toBe('warning');
    expect(fetchLevel({ failures: 2, stale: false })).toBe('info');
    expect(fetchLevel({ failures: 0 })).toBeNull();
    expect(fetchLevel(null)).toBeNull();
  });
});
