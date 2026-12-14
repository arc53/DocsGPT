import { afterEach, describe, expect, it } from 'vitest';

import i18next from 'i18next';

import i18n from '../locale/i18n';
import {
  abbreviateCount,
  chunkAuthor,
  chunkDocument,
  chunkLink,
  chunkLocation,
  chunkModified,
  chunkPreviewText,
  chunkTitle,
  formatChunkTokens,
  labelLocation,
  UNKNOWN_TOKEN_COUNT,
} from './chunkUtils';

type ChunkMetadata = Parameters<typeof formatChunkTokens>[0];

describe('formatChunkTokens', () => {
  const language = i18next.language;
  afterEach(() => {
    i18next.language = language;
  });

  it('formats a numeric count with separators', () => {
    i18next.language = 'en';
    expect(formatChunkTokens({ token_count: 1234 })).toBe('1,234');
  });

  it('formats a count a store handed back as a string', () => {
    i18next.language = 'en';
    expect(formatChunkTokens({ token_count: '1234' })).toBe('1,234');
  });

  // Bugs row 8: the app language's separators, not the browser's.
  it('groups in the app language', () => {
    i18next.language = 'de';
    expect(formatChunkTokens({ token_count: 11420 })).toBe('11.420');
  });

  it('falls back to a dash when the count is unusable', () => {
    for (const token_count of [undefined, 0, -1, 'abc', '']) {
      expect(formatChunkTokens({ token_count })).toBe(UNKNOWN_TOKEN_COUNT);
    }
  });

  it('tolerates metadata the store returned as null', () => {
    expect(formatChunkTokens(null as unknown as ChunkMetadata)).toBe(
      UNKNOWN_TOKEN_COUNT,
    );
  });
});

describe('chunkPreviewText', () => {
  it('strips markdown heading markers and folds line breaks', () => {
    expect(
      chunkPreviewText('##### Taxation and\n\n##### Customs Union\n# 2026'),
    ).toBe('Taxation and · Customs Union · 2026');
  });

  it('collapses dot leaders and runs of whitespace', () => {
    expect(chunkPreviewText('List of Tables......................12')).toBe(
      'List of Tables … 12',
    );
    expect(chunkPreviewText('a   b\t\tc')).toBe('a b c');
  });

  it('keeps ordinary text, an ellipsis and a hash inside a line', () => {
    expect(chunkPreviewText('Wait... issue #12 is open.')).toBe(
      'Wait... issue #12 is open.',
    );
    expect(chunkPreviewText('')).toBe('');
  });
});

describe('abbreviateCount', () => {
  it('shortens where the language has a short form', () => {
    expect(abbreviateCount(1234, 'en')).toBe('1.2K');
    expect(abbreviateCount(1500000, 'en')).toBe('1.5M');
    expect(abbreviateCount(1234, 'ru')).toBe('1,2\u00a0тыс.');
    expect(abbreviateCount(1500000, 'ja')).toBe('150万');
  });

  // de and ja have no compact thousands: the digits still group.
  it('groups the digits where it has none', () => {
    expect(abbreviateCount(1234, 'de')).toBe('1.234');
    expect(abbreviateCount(1234, 'ja')).toBe('1,234');
    expect(abbreviateCount(1500000, 'de')).toBe('1,5\u00a0Mio.');
  });

  it('leaves counts under a thousand as they are', () => {
    expect(abbreviateCount(999, 'en')).toBe('999');
    expect(abbreviateCount(0, 'zh-TW')).toBe('0');
  });
});

describe('chunkLocation', () => {
  afterEach(async () => {
    await i18n.changeLanguage('en');
  });

  it('words pages and rows in the app language; numbers, times and headings stay', async () => {
    await i18n.changeLanguage('de');
    expect(
      chunkLocation({
        loc: { page_start: 3, page_end: 5, heading_path: ['A'] },
      }),
    ).toBe('S. 3–5 · § A');
    expect(chunkLocation({ loc: { page_start: 14 } })).toBe('S. 14');
    expect(
      chunkLocation({ loc: { sheet: 'Q1', row_start: 2, row_end: 40 } }),
    ).toBe('Q1 · Zeilen 2–40');
    expect(chunkLocation({ loc: { row_start: 7, t_start: 65 } })).toBe(
      '1:05 · Zeile 7',
    );
  });

  it('reads pages, headings, a time range and a sheet, as answers cite them', () => {
    expect(
      chunkLocation({
        loc: {
          page_start: 14,
          page_end: 14,
          heading_path: ['§ 7 Liability', ' 7.2  Limitation '],
        },
      }),
    ).toBe('p. 14 · § § 7 Liability › 7.2 Limitation');
    expect(chunkLocation({ loc: { page_start: 3, page_end: 5 } })).toBe(
      'pp. 3–5',
    );
    expect(chunkLocation({ loc: { t_start: 724, t_end: 3771.5 } })).toBe(
      '12:04–1:02:51',
    );
    expect(
      chunkLocation({ loc: { sheet: 'Q1', row_start: 2, row_end: 40 } }),
    ).toBe('Q1 · rows 2–40');
    expect(chunkLocation({ loc: { row_start: '7' } })).toBe('row 7');
  });

  it('is null for a chunk without a readable place', () => {
    expect(chunkLocation({})).toBeNull();
    // A store can hand back anything a loader wrote.
    expect(
      chunkLocation({ loc: 'p. 3' } as unknown as ChunkMetadata),
    ).toBeNull();
    expect(
      chunkLocation({
        loc: { page_start: 'inf', heading_path: [' ', null], t_start: -1 },
      }),
    ).toBeNull();
  });
});

/**
 * `[loc the server sends, its English location]`: the `loc` and `location`
 * columns of `LOCATION_CASES` in `tests/retriever/test_labels.py`, which checks
 * the server words each `loc` to the same string. Keep the two tables alike.
 */
const LOCATION_CASES: [Record<string, unknown>, string][] = [
  [{ page_start: 3, page_end: 3 }, 'p. 3'],
  [{ page_start: 3, page_end: 5 }, 'pp. 3–5'],
  [{ heading_path: ['Setup', 'Install now'] }, '§ Setup › Install now'],
  [{ t_start: 724, t_end: 771 }, '12:04–12:51'],
  [{ t_start: 3725.4 }, '1:02:05'],
  [{ sheet: 'Q1', row_start: 2, row_end: 40 }, 'Q1, rows 2–40'],
  [{ row_start: 7 }, 'row 7'],
  [
    {
      page_start: 14,
      heading_path: ['§ 7 Liability', '7.2 Limitation'],
      t_start: 65,
      sheet: 'Q3',
      row_start: 2,
      row_end: 2,
    },
    'p. 14, § § 7 Liability › 7.2 Limitation, 1:05, Q3, row 2',
  ],
  [{ page_start: 14, page_end: 14, row_start: 7 }, 'p. 14, row 7'],
  [{ page_start: 2, heading_path: ['3'] }, 'p. 2, § 3'],
  [{ t_start: 60 }, '1:00'],
  [
    { key: 'reports/q1.pdf', page_start: 2, page_end: 2 },
    'reports/q1.pdf, p. 2',
  ],
  [{ key: 'a/b.txt' }, 'a/b.txt'],
];

describe('labelLocation', () => {
  afterEach(async () => {
    await i18n.changeLanguage('en');
  });

  it.each(LOCATION_CASES)(
    'words %j in English as the server does',
    (loc, location) => {
      expect(labelLocation({ loc, location: 'stored' })).toBe(location);
    },
  );

  it('words the parts in the app language; numbers, keys and headings stay', async () => {
    await i18n.changeLanguage('de');
    expect(
      labelLocation({
        loc: { key: 'r/q1.xlsx', sheet: 'Q1', row_start: 2, row_end: 40 },
        location: 'r/q1.xlsx, Q1, rows 2–40',
      }),
    ).toBe('r/q1.xlsx, Q1, Zeilen 2–40');
    expect(
      labelLocation({
        loc: { page_start: 3, page_end: 5, heading_path: ['A'] },
      }),
    ).toBe('S. 3–5, § A');
  });

  it('falls back to the stored location without a loc this client can word', () => {
    // An answer stored before the loc was sent.
    expect(labelLocation({ location: ' p. 3, § Setup ' })).toBe(
      'p. 3, § Setup',
    );
    // A part a later server words that this client does not know.
    expect(
      labelLocation({
        loc: { page_start: 3, paragraph: 4 },
        location: 'p. 3, ¶ 4',
      }),
    ).toBe('p. 3, ¶ 4');
    expect(labelLocation({ loc: 'p. 3', location: 'p. 3' })).toBe('p. 3');
    expect(labelLocation({ loc: { page_start: 'x' }, location: 'p. 3' })).toBe(
      'p. 3',
    );
  });

  it('is null with neither a loc nor a location', () => {
    expect(labelLocation({})).toBeNull();
    expect(labelLocation(undefined)).toBeNull();
    expect(labelLocation({ loc: null, location: '  ' })).toBeNull();
  });
});

describe('chunkModified', () => {
  it("is the document's UTC day: modified, else created, else an older date", () => {
    expect(
      chunkModified({
        origin_modified_at: '2026-03-18T23:30:00-02:00',
        origin_created_at: '2026-01-01',
      }),
    ).toBe('2026-03-19');
    expect(chunkModified({ origin_created_at: '2026-01-02T00:00:00Z' })).toBe(
      '2026-01-02',
    );
    expect(
      chunkModified({
        origin_modified_at: 'soon',
        last_modified: 'Tue, 02 Jan 2024 03:04:05 GMT',
      }),
    ).toBe('2024-01-02');
  });

  it('is null without a date', () => {
    expect(chunkModified({ title: 'T' })).toBeNull();
  });
});

describe('chunkAuthor, chunkDocument, chunkTitle and chunkLink', () => {
  it('joins several authors and trims one', () => {
    expect(chunkAuthor({ author: ['Ann', ' ', 'Bo  Li'] })).toBe('Ann, Bo Li');
    expect(chunkAuthor({ author: '  ' })).toBeNull();
  });

  it("names the document by its path, else an older chunk's file", () => {
    expect(
      chunkDocument({ path: 'contracts/msa.pdf', source: 'x', filename: 'm' }),
    ).toBe('contracts/msa.pdf');
    expect(chunkDocument({ file_path: 'a/b.md', source: 'b.md' })).toBe(
      'a/b.md',
    );
    expect(chunkDocument({ source: 'Nordic Freight Schedule B.pdf' })).toBe(
      'Nordic Freight Schedule B.pdf',
    );
    expect(chunkDocument({})).toBeNull();
  });

  it('keeps the path as stored, so the host finds the file by it', () => {
    // An upload's name can keep a double space; folding it would ask the
    // catalog for a file it doesn't hold.
    expect(chunkDocument({ path: 'Q1  report.pdf' })).toBe('Q1  report.pdf');
    expect(chunkDocument({ path: '  ', source: 'a  b.md' })).toBe('a  b.md');
  });

  it("titles a chunk by its own title, else its file's name", () => {
    expect(chunkTitle({ title: 'Halvorsen MSA', path: 'a/b.pdf' })).toBe(
      'Halvorsen MSA',
    );
    expect(chunkTitle({ title: ' ', source: 'contracts/Schedule B.pdf' })).toBe(
      'Schedule B.pdf',
    );
    expect(chunkTitle({})).toBeNull();
  });

  it('links only to a web address', () => {
    expect(chunkLink({ url: 'https://example.com/a' })).toBe(
      'https://example.com/a',
    );
    expect(chunkLink({ url: 'javascript:alert(1)' })).toBeNull();
    expect(chunkLink({ url: 'not a url' })).toBeNull();
    expect(chunkLink({})).toBeNull();
  });

  it('drops a user name and password from the link, as the document panel does', () => {
    expect(
      chunkLink({ url: 'https://user:secret@intranet.example.com/a?b=1' }),
    ).toBe('https://intranet.example.com/a?b=1');
    expect(chunkLink({ url: 'http://user@example.com:8080/x' })).toBe(
      'http://example.com:8080/x',
    );
    expect(chunkLink({ url: 'javascript://user:pw@x/%0aalert(1)' })).toBeNull();
  });
});
