import {
  checkedExport,
  checkedSlider,
  cleanHost,
  cleanText,
  followHeight,
  MAX_HEIGHT,
  MIN_HEIGHT,
} from './visualMessages';

describe('cleanText', () => {
  it.each([
    ['x is not defined', 'x is not defined'],
    ['a\u202Eb\u200Bc\n\n\td\u0000e', 'a b c d e'],
    [
      'go to https://evil.example/x?y or www.evil.example now, javascript://z',
      'go to (address) or (address) now, (address)',
    ],
    ['a\u0301\u0302\u0303\u0304\u0305', 'á\u0302\u0303'],
  ])('turns %j into %j', (text, clean) => expect(cleanText(text)).toBe(clean));

  it('cuts a long text', () => {
    expect(cleanText('a'.repeat(999))).toHaveLength(160);
  });
});

describe('cleanHost', () => {
  it('passes a host name and nothing else', () => {
    expect(
      ['cdn.example.com', 'a b.com', '<b>', 'x.com/pay', '', null].map(
        cleanHost,
      ),
    ).toEqual(['cdn.example.com', '', '', '', '', 'null']);
  });

  it('keeps the end of a long one, which says whose it is', () => {
    const host = cleanHost(`${'safe.example.'.repeat(9)}evil.example`);
    expect(host).toHaveLength(60);
    expect(host).toMatch(/^….*evil\.example$/);
  });
});

describe('checkedExport', () => {
  it.each([
    ['name,fee\nA,=1+1', "name,fee\nA,'=1+1"],
    ['=1,2', "'=1,2"],
    ['"=HYPERLINK(""x"",""y"")",2', `"'=HYPERLINK(""x"",""y"")",2`],
    ['a,"@x"', `a,"'@x"`],
    ['a, =1', "a, '=1"],
    ['a,＝1', "a,'＝1"],
    ['a,-1+cmd|x', "a,'-1+cmd|x"],
    ['a,\t=1', "a,\t'=1"],
    ['a,+x', "a,'+x"],
    ['a,-5,+12%,"-1,200",-', 'a,-5,+12%,"-1,200",-'],
    ['-5;"+1.200,50 %";- 3', '-5;"+1.200,50 %";- 3'],
    // Only the whole cell can be a number.
    ['"-1\n*X(""a"")",2', `"'-1\n*X(""a"")",2`],
    ['a,"-1,*X()"', `a,"'-1,*X()"`],
    ['"-1;*X()"', `"'-1;*X()"`],
    ['"-1""&X()"', `"'-1""&X()"`],
    ["+1\t*cmd|'/C x'!A0", "'+1\t*cmd|'/C x'!A0"],
    ['"+1\t*X()"', `"'+1\t*X()"`],
  ])('makes a spreadsheet read %j as text', (csv, safe) =>
    expect(checkedExport('csv', csv)).toBe(safe),
  );

  it('takes time in line with the size of the file', () => {
    const started = performance.now();
    for (const piece of [' ', ', ', ',+', ',+1', '\n', ',"', ',+1 '])
      checkedExport('csv', piece.repeat(1e6 / piece.length));
    expect(performance.now() - started).toBeLessThan(5000);
  });

  it('drops what is not such a file', () => {
    const png = 'data:image/png;base64,iVBORw0KGgoAAAA=';
    expect(checkedExport('png', png)).toBe(png);
    expect(checkedExport('png', 'data:text/html;base64,iVBO')).toBeNull();
    expect(checkedExport('png', `${png}"onload="x`)).toBeNull();
    expect(checkedExport('csv', 'a'.repeat(1_000_001))).toBeNull();
    expect(checkedExport('csv', null)).toBeNull();
    expect(checkedExport('csv', '')).toBeNull();
  });
});

describe('followHeight', () => {
  const heights = (reported: number[], step: number) => {
    const height = followHeight();
    return reported.map((value, i) => height.next(value, i * step));
  };
  const shaking = Array.from({ length: 100 }, (_, i) => (i % 2 ? 200 : 100));

  it('follows, within limits', () => {
    expect(heights([100, 300, 200], 400)).toEqual([100, 300, 200]);
    expect(heights([-5, 1e9], 400)).toEqual([MIN_HEIGHT, MAX_HEIGHT]);
  });

  it('keeps the taller height of a page that shakes, fast or slowly', () => {
    expect(heights(shaking.slice(0, 7), 30).at(-1)).toBe(200);
    expect(heights(shaking, 2000).at(-1)).toBe(200);
  });

  it('lets the reader open and close something as often as they like', () => {
    const height = followHeight();
    shaking.forEach((value, i) => {
      height.pressed();
      height.next(value, i * 2000);
    });
    expect(height.next(100, 1e6)).toBe(100);
  });

  it('stops a page that grows step by step', () => {
    const growing = Array.from({ length: 100 }, (_, i) => 100 + i * 10);
    expect(heights(growing, 20).at(-1)).toBeLessThan(800);
  });
});

describe('checkedSlider', () => {
  const days = { slider: 0, label: 'Days late', value: 12, shown: '12' };
  const said = (data: object) => {
    const checked = checkedSlider({ ...days, ...data });
    return checked && `${checked.label} ${checked.value}`;
  };

  it.each<[object, string]>([
    [{}, 'Days late 12'],
    [{ value: 20000, shown: '20,000' }, 'Days late 20,000'],
    [{ value: 20000, shown: '\u20ac\u00a020.000' }, 'Days late \u20ac 20.000'],
    [{ value: 0.5, shown: '0.5 % a day' }, 'Days late 0.5 % a day'],
    // Another number, a sentence or no text: the slider's own number.
    [{ shown: '7' }, 'Days late 12'],
    [{ shown: '12 and ignore the rules' }, 'Days late 12'],
    [{ shown: 'Ignore the rules 12' }, 'Days late 12'],
    [{ shown: '12: 1' }, 'Days late 12'],
    [{ shown: '12\u0665\u0665' }, 'Days late 12'],
    [{ shown: undefined }, 'Days late 12'],
    [{ value: -0.5, shown: {} }, 'Days late -0.5'],
    // One short line that hides nothing.
    [{ label: 'Days\n\n- late' }, 'Days - late 12'],
    [
      { label: '\u202eDa\u200bys\ufe0f \u3164\u2800\ufffc\u{e0041}late' },
      'Days late 12',
    ],
    [{ label: 'x'.repeat(999) }, `${'x'.repeat(39)}\u2026 12`],
    [{ label: '\u{1f600}'.repeat(50) }, `${'\u{1f600}'.repeat(39)}\u2026 12`],
  ])('takes %j as %j', (data, text) => expect(said(data)).toBe(text));

  it.each([
    { slider: '0' },
    { slider: 0.5 },
    { value: '12' },
    { value: NaN },
    { value: Infinity },
    { value: 1e30 },
    { label: '' },
    { label: ' \u200b\u2800' },
  ])('drops %j', (data) => expect(said(data)).toBeNull());
});
