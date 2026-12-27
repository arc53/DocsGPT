// The frame's own scripts (docsgpt/visuals/frame_src): what can be tested
// without a browser. tests/e2e/visuals tests the frame as a whole.
import chartData from '../../../docsgpt/visuals/frame_src/chart-data.js?raw';
import loopGuard from '../../../docsgpt/visuals/frame_src/loop-guard.js?raw';
import numbers from '../../../docsgpt/visuals/frame_src/numbers.js?raw';

type Series = {
  name: string;
  color: string;
  dashed: boolean;
  values: (number | null)[];
};
type ChartData = {
  kind: string;
  rows: { name: string }[];
  series: Series[];
  ordered: boolean;
  write: (value: number) => string;
};
type Separators = { decimal: string; group: string };

const frame = new Function(
  `${loopGuard}
  ${numbers}
  ${chartData}
  return { guardLoops, numberSeparators, readNumber, chartData };`,
)() as {
  guardLoops: (code: string) => string;
  numberSeparators: (cells: string[], lang: string) => Separators;
  readNumber: (
    cell: string,
    separators: Separators,
  ) => { value: number } | null;
  chartData: (table: Element) => ChartData;
};

describe('loop guard', () => {
  const ENDLESS = 'a loop did not end';
  /** Runs guarded code; a loop may turn 1000 times. */
  const run = (code: string): unknown[] | string => {
    const out: unknown[] = [];
    let rounds = 0;
    const tick = () => {
      if (++rounds > 1000) throw new Error(ENDLESS);
      return true;
    };
    function* each(list: Iterable<unknown>) {
      for (const item of list) {
        tick();
        yield item;
      }
    }
    try {
      new Function('out', '__loopTick', '__loopEach', frame.guardLoops(code))(
        out,
        tick,
        each,
      );
      return out;
    } catch (error) {
      return (error as Error).message;
    }
  };

  it.each([
    'while(true);',
    'while(1){}',
    'for(;;);',
    'for(let i=0;;i++){}',
    'do{}while(true)',
    'do ; while(1)',
    'let i=10;while(i>0)i++',
    'for(let i=0;i<10;i--){}',
    'const a=[1];for(const x of a)a.push(x)',
    'const a=[{b:1}];for(const {b} of a)a.push({b})',
    'const a=[{b:1}];for(let {b=/}/} of a)a.push({b})',
    'const r=/[/]/;while(true);',
    'const s=`${(()=>{while(true);})()}`',
  ])('stops %s', (code) => expect(run(code)).toBe(ENDLESS));

  it.each<[string, unknown[]]>([
    ['a:for(;;){for(;;){break a}}out.push(1)', [1]],
    ['for(let i=0;i<3;i++)out.push(i)', [0, 1, 2]],
    ['for(const x of [1,2])out.push(x)', [1, 2]],
    ['for(const [k,v] of Object.entries({a:1}))out.push(k,v)', ['a', 1]],
    ['for(const k in {a:1,b:2})out.push(k)', ['a', 'b']],
    ['let n=0;do n++;while(n<3);out.push(n)', [3]],
    ['let n=4;while(n-->0)out.push(n)', [3, 2, 1, 0]],
    ['for(let i=0,j=5;i<j;i++,j--)out.push(i+j)', [5, 5, 5]],
    ['const r=/while(1)[/]/g;out.push(r.source.length)', [11]],
    ['const s="while(true)";out.push(s)', ['while(true)']],
    ['const f=o=>o.for(2);out.push(f({for(x){return x}}))', [2]],
    [
      'out.push(`a${[1,2].map(x=>`<b>${x/2}</b>`).join("")}for(;;)`)',
      ['a<b>0.5</b><b>1</b>for(;;)'],
    ],
    ['let x=4;x++ /2;out.push(x/2/1)', [2.5]],
    ['if(1)/a/.test("a")&&out.push(1)', [1]],
    ['const o={a:4}.a/2/1;out.push(o)', [2]],
    ['var of=[1];for(var x of of)out.push(x)', [1]],
    [
      'for(let i=0;i<2;i++){for(let j=0;j<2;j++){if(j)continue;out.push(i)}}',
      [0, 1],
    ],
    ['for (let i = 0 /*c*/; /*d*/; ) { break } out.push(9)', [9]],
    [
      'class A{*[Symbol.iterator](){let i=0;while(i<2)yield i++}};for(const x of new A)out.push(x)',
      [0, 1],
    ],
  ])('leaves the result of %s', (code, result) =>
    expect(run(code)).toEqual(result),
  );
});

describe('numbers in a table', () => {
  it.each<[string[], string, (number | null)[]]>([
    [['€4,200', '€900'], 'en', [4200, 900]],
    [['4.200 €', '12.600 €'], 'de', [4200, 12600]],
    [['1 234,5', '2 100,0'], 'fr', [1234.5, 2100]],
    [['1\u202f234,5'], 'fr', [1234.5]],
    [['−3%', '+12%', '-7 %', '–4%'], 'en', [-3, 12, -7, -4]],
    [['4.2k', '12.6k', '900'], 'en', [4200, 12600, 900]],
    [['', '—', 'n/a', '-'], 'en', [null, null, null, null]],
    [['(120)', '80'], 'en', [-120, 80]],
    [['1.085', '1.092'], 'en', [1.085, 1.092]],
    [['4.200', '900'], 'en', [4200, 900]],
    [['4,200', '900'], 'de', [4200, 900]],
    [['1.085', '1,2'], 'de', [1085, 1.2]],
    [['1,234,567.89'], 'de', [1234567.89]],
    [['1.234.567,89'], 'en', [1234567.89]],
    [['1.4M', '€2.25M'], 'en', [1.4e6, 2.25e6]],
    [['1,4 Mio. €'], 'de', [1.4e6]],
    [['3,2 млн'], 'ru', [3.2e6]],
    [['1.2億'], 'ja', [1.2e8]],
    [['0.125'], 'en', [0.125]],
    [['0.125', '900'], 'en', [0.125, 900]],
    [['−€1,200', '€-50', 'EUR −300'], 'en', [-1200, -50, -300]],
    [['42 (12%)', '30 (8%)'], 'en', [42, 30]],
    [["12'500"], 'de-CH', [12500]],
    [['12 days', '3 days'], 'en', [12, 3]],
    [['12600'], 'en', [12600]],
    [['4,200', '3,900', '4,750'], 'de', [4200, 3900, 4750]],
    [['1,659', '1,712', '1,700'], 'de', [1.659, 1.712, 1.7]],
    [['.5%'], 'en', [0.5]],
    [['100', '1.5'], 'en', [100, 1.5]],
    [['12.05.2026', '4,500'], 'en', [12052026, 4500]],
    [[`5 ${'words '.repeat(20)}`, '3'], 'en', [null, 3]],
  ])('reads %j in %s', (cells, lang, values) => {
    const separators = frame.numberSeparators(cells, lang);
    const read = cells.map(
      (cell) => frame.readNumber(cell, separators)?.value ?? null,
    );
    read.forEach((value, i) => {
      const wanted = values[i];
      if (wanted === null) expect(value).toBeNull();
      else expect(value).toBeCloseTo(wanted, 6);
    });
  });
});

describe('chart data', () => {
  const read = (html: string) => {
    const page = new DOMParser().parseFromString(
      `<html lang="en"><body>${html}</body></html>`,
      'text/html',
    );
    return frame.chartData(page.querySelector('table') as Element);
  };
  const row = (cells: (string | number)[], tag = 'td') =>
    `<tr>${cells.map((cell) => `<${tag}>${cell}</${tag}>`).join('')}</tr>`;
  const table = (
    kind: string,
    head: string[],
    ...rows: (string | number)[][]
  ) =>
    `<table data-chart="${kind}"><thead>${row(head, 'th')}</thead><tbody>${rows
      .map((cells) => row(cells))
      .join('')}</tbody></table>`;

  it('leaves a total row, a total column and percentages out', () => {
    const data = read(
      table(
        'stacked',
        ['Quarter', 'A', 'B', 'All', 'Share of A'],
        ['Q1', 10, 30, 40, '25%'],
        ['Q2', 20, 20, 40, '50%'],
        ['Q3', 1, 2, 3, '33%'],
        ['Total', 31, 52, 83, '37%'],
      ),
    );
    expect(data.series.map((one) => one.name)).toEqual(['A', 'B']);
    expect(data.rows.map((one) => one.name)).toEqual(['Q1', 'Q2', 'Q3']);
    expect(data.ordered).toBe(true);
  });

  it('stays a table when one column would be too small to see', () => {
    const claims = (kind: string, count: number) =>
      table(
        kind,
        ['Status', 'Claims', 'Amount (EUR)'],
        ['Paid', count, '41,200'],
        ['Open', 0, '18,900'],
      );
    expect(() => read(claims('grouped', 34))).toThrow('too small');
    expect(() => read(claims('columns', 34))).toThrow('too small');
    expect(read(claims('grouped', 900)).series).toHaveLength(2);
    // Nothing at all is an answer too, and in a sum a small part is part of it.
    expect(read(claims('grouped', 0)).series).toHaveLength(2);
    expect(read(claims('stacked', 34)).series).toHaveLength(2);
  });

  it.each([
    ['2025, 2026', ['2025', '2026', 'Change'], [3, 5, '+2'], [6, 4, '−2']],
    ['A, B, C', ['A', 'B', 'C'], [3, 5, 2], [6, 7, 1]],
    ['Fee', ['Fee', 'Quarter'], [4200, 'Q1'], [4700, 'Q2']],
  ])('draws %s and no change or quarter', (names, head, ...rows) => {
    const data = read(
      table(
        'columns',
        ['Name', ...head],
        ...rows.map((cells, i) => [`Row ${i}`, ...cells]),
      ),
    );
    expect(data.series.map((one) => one.name).join(', ')).toBe(names);
  });

  it('adds up what comes after the eight largest', () => {
    const names = 'ABCDEFGHIJ'.split('');
    const data = read(
      table(
        'stacked',
        ['Year', ...names],
        ['2025', ...names.map((_, i) => 100 - i)],
        ['2026', ...names.map((_, i) => 100 - i)],
      ),
    );
    expect(data.series).toHaveLength(9);
    const other = data.series[8];
    expect(other).toMatchObject({
      name: 'Other (2)',
      color: '--chart-other',
      values: [183, 183],
    });
    expect(data.series[7].color).toBe('--chart-8');
  });

  it('colours by meaning, then by highlight, then in order', () => {
    const colors = (html: string) => read(html).series.map((one) => one.color);
    const rows = [
      ['Q1', 1, 2],
      ['Q2', 3, 4],
    ];
    const plain = table('line', ['Quarter', 'A', 'B'], ...rows);
    expect(colors(plain)).toEqual(['--chart-1', '--chart-2']);
    expect(read(plain).series[1].dashed).toBe(true);
    expect(colors(plain.replace('<th>B', '<th data-tone="bad">B'))).toEqual([
      '--chart-1',
      '--destructive',
    ]);
    expect(colors(plain.replace('<th>B', '<th data-focus>B'))).toEqual([
      '--chart-quiet',
      '--chart-1',
    ]);
    expect(
      colors(table('columns', ['Quarter', 'Fees 2025', 'Fees 2026'], ...rows)),
    ).toEqual(['--chart-other', '--chart-1']);
  });

  it('shows parts of a whole only when no part is negative', () => {
    const share = table('pie', ['Part', 'Fees'], ['A', '€60'], ['B', '€40']);
    expect(read(share)).toMatchObject({
      kind: 'share',
      rows: [{ name: 'Fees' }],
      series: [{ name: 'A' }, { name: 'B' }],
    });
    expect(read(share).write(1200)).toBe('€1,200');
    expect(read(share.replace('€40', '−€40')).kind).toBe('bars');
  });

  it('throws without numbers, so the table stays on show', () => {
    expect(() => read(table('columns', ['A', 'B'], ['x', 'none']))).toThrow();
  });

  it('throws with more numbers than a chart can show', () => {
    const rows = Array.from({ length: 5001 }, (_, i) => [`r${i}`, i]);
    expect(() => read(table('line', ['A', 'B'], ...rows))).toThrow('Too many');
  });
});
