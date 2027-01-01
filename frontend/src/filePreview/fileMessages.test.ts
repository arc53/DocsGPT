import { checkedLink, checkedName, checkedState } from './fileMessages';

const zoom = { percent: 66.4, fit: 'page', canFitText: true };
const paged = { place: { at: 2, count: 7 }, sheets: null, zoom };
const book = {
  place: null,
  sheets: [
    { id: 's1', name: 'Costs', current: true },
    { id: 's2', name: 'Rent', current: false },
  ],
  zoom: { percent: 100, fit: null, canFitText: false },
};

describe('checkedState', () => {
  it('passes a page and a zoom in whole percent', () => {
    expect(checkedState('docx', paged)).toEqual({
      ...paged,
      zoom: { ...zoom, percent: 66 },
    });
  });

  it('passes the sheets of a workbook', () => {
    expect(checkedState('xlsx', book)).toEqual(book);
  });

  it('takes nothing that the kind of file does not have', () => {
    expect(checkedState('pdf', { ...paged, sheets: book.sheets })?.sheets).toBe(
      null,
    );
    expect(checkedState('xlsx', { ...book, place: paged.place })?.place).toBe(
      null,
    );
    // Only Word and PDF have a text column.
    expect(checkedState('pptx', paged)?.zoom.canFitText).toBe(false);
    expect(
      checkedState('pptx', { ...paged, zoom: { ...zoom, fit: 'text' } })?.zoom
        .fit,
    ).toBe(null);
  });

  it('takes the sheets of a workbook with the name of another kind', () => {
    expect(checkedState('docx', book)).toEqual(book);
    expect(checkedState('xlsx', paged)?.place).toEqual(paged.place);
  });

  it.each([
    null,
    'state',
    [],
    {},
    { ...paged, zoom: null },
    { ...paged, zoom: { ...zoom, percent: '66' } },
    { ...paged, zoom: { ...zoom, percent: NaN } },
    { ...paged, zoom: { ...zoom, percent: 0 } },
    { ...paged, zoom: { ...zoom, percent: 1e9 } },
  ])('drops %j', (state) => expect(checkedState('docx', state)).toBeNull());

  it.each([
    { at: 0, count: 7 },
    { at: 8, count: 7 },
    { at: 1.5, count: 7 },
    { at: 1, count: Infinity },
    { at: '1', count: 7 },
    'first',
  ])('has no place for %j', (place) =>
    expect(checkedState('docx', { ...paged, place })?.place).toBeNull(),
  );

  it('drops what is no sheet, and a second one with the same id', () => {
    const sheets = [
      ...book.sheets,
      { id: 's1', name: 'Again', current: false },
      { id: 3, name: 'Number', current: false },
      { id: 'x'.repeat(999), name: 'Long', current: false },
      null,
    ];
    expect(checkedState('xlsx', { ...book, sheets })?.sheets).toEqual(
      book.sheets,
    );
    expect(checkedState('xlsx', { ...book, sheets: 'all' })?.sheets).toEqual(
      [],
    );
  });

  it('cleans the names of sheets', () => {
    const named = (name: unknown) =>
      checkedState('xlsx', {
        ...book,
        sheets: [{ id: 'a', name, current: 'yes' }],
      })?.sheets?.[0];
    expect(named('a\u202Eb\n')).toEqual({
      id: 'a',
      name: 'ab',
      current: false,
    });
    expect(named('n'.repeat(500))?.name).toHaveLength(100);
    // A sheet can be named with a space. Its place says which one it is.
    expect(named(' ')?.name).toBe('1');
    expect(named(undefined)?.name).toBe('1');
  });

  it('keeps no more sheets than a bar can show', () => {
    const sheets = Array.from({ length: 5000 }, (_, id) => ({
      id: `${id}`,
      name: 'S',
      current: false,
    }));
    const state = checkedState('xlsx', { ...book, sheets });
    expect(state?.sheets).toHaveLength(1000);
    expect(state?.originalCount).toBe(5000);
    const capped = { ...book, sheets: sheets.slice(0, 1000) };
    expect(checkedState('xlsx', capped)?.originalCount).toBeUndefined();
    expect(
      checkedState('docx', { ...capped, originalCount: 1001 })?.originalCount,
    ).toBe(1001);
  });

  it('counts the reachable PDF pages separately from the whole file', () => {
    const place = { at: 5000, count: 5000 };
    expect(
      checkedState('pdf', { ...paged, place, originalCount: 5100 }),
    ).toMatchObject({ place, originalCount: 5100 });
    expect(
      checkedState('pdf', { ...paged, place, originalCount: 5000 })
        ?.originalCount,
    ).toBeUndefined();
    expect(
      checkedState('docx', { ...paged, place, originalCount: 5100 })
        ?.originalCount,
    ).toBeUndefined();
    // Older frames send the full count as the page count.
    expect(
      checkedState('pdf', { ...paged, place: { at: 5000, count: 5100 } }),
    ).toMatchObject({ place, originalCount: 5100 });
    expect(
      checkedState('pdf', { ...paged, place: { at: 5001, count: 5100 } })
        ?.place,
    ).toBeNull();
  });

  it.each([null, '5001', -1, 4999, 5000.5, Infinity, 1e12])(
    'ignores an invalid original count of %j',
    (originalCount) => {
      const place = { at: 1, count: 5000 };
      expect(
        checkedState('pdf', { ...paged, place, originalCount })?.originalCount,
      ).toBeUndefined();
    },
  );

  it('ignores truncation claims without a full preview', () => {
    expect(
      checkedState('pdf', { ...paged, originalCount: 5001 })?.originalCount,
    ).toBeUndefined();
    expect(
      checkedState('xlsx', { ...book, originalCount: 1001 })?.originalCount,
    ).toBeUndefined();
  });
});

describe('checkedLink', () => {
  it.each([
    ['https://example.com/a b?q=ü#x', 'https://example.com/a%20b?q=%C3%BC#x'],
    [' HTTP://Example.COM ', 'http://example.com/'],
    ['mailto:a@example.com?subject=Hi', 'mailto:a@example.com?subject=Hi'],
    // What looks like the host is a name to log in with.
    ['https://bank.example@evil.example/', 'https://evil.example/'],
    // Letters of another alphabet show.
    ['https://bаnk.example', 'https://xn--bnk-6cd.example/'],
  ])('turns %j into %j', (url, link) => expect(checkedLink(url)).toBe(link));

  it.each([
    'javascript:alert(1)',
    'java\nscript:alert(1)',
    'data:text/html,x',
    'blob:https://example.com/1',
    'file:///etc/passwd',
    'vbscript:x',
    'ms-word:ofe|u|https://evil.example',
    'about:blank',
    '/api/user',
    '//example.com',
    'https://',
    'mailto:',
    '#part',
    '',
    `https://example.com/${'a'.repeat(9000)}`,
    null,
    7,
    { toString: () => 'https://example.com' },
  ])('drops %j', (url) => expect(checkedLink(url)).toBeNull());
});

describe('checkedName', () => {
  it.each([
    'font/Carlito-Regular',
    'pdf/cmaps/Adobe-Japan1-UCS2.bcmap',
    'pdf/standard_fonts/FoxitFixed.pfb',
    'pdf/wasm/openjpeg_nowasm_fallback.js',
  ])('passes %j', (name) => expect(checkedName(name)).toBe(name));

  it.each([
    'font/../../api/user',
    'font/a/b',
    'https://example.com/font/x',
    'pdf/cmaps/',
    'pdf/cmaps/.',
    'pdf/other/x',
    `font/${'x'.repeat(200)}`,
    '__proto__',
    null,
  ])('drops %j', (name) => expect(checkedName(name)).toBeNull());
});
