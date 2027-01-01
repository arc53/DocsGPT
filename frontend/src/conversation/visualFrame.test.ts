// The frame's own scripts (docsgpt/visuals/frame_src): what can be tested
// without a browser. tests/e2e/visuals tests the frame as a whole.
import chartData from '../../../docsgpt/visuals/frame_src/chart-data.js?raw';
import loopGuard from '../../../docsgpt/visuals/frame_src/loop-guard.js?raw';
import numbers from '../../../docsgpt/visuals/frame_src/numbers.js?raw';
import pictures from '../../../docsgpt/visuals/frame_src/pictures.js?raw';
import { checkedExport } from './visualMessages';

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
  return { guardLoops, numberSeparators, readNumber, chartData, plainRows };`,
)() as {
  guardLoops: (code: string) => string;
  numberSeparators: (cells: string[], lang: string) => Separators;
  readNumber: (
    cell: string,
    separators: Separators,
  ) => { value: number } | null;
  chartData: (table: Element) => ChartData;
  plainRows: (table: Element) => string[][];
};

function pictureFrame() {
  const send = vi.fn();
  const { paintSvg, receivePainted } = new Function(
    'send',
    `${pictures}\nreturn { paintSvg, receivePainted };`,
  )(send) as {
    paintSvg: (svg: string) => Promise<string | null>;
    receivePainted: (reply: { id: number; painted: string | null }) => void;
  };
  return { send, paintSvg, receivePainted };
}

it('leaves room for frame messages throughout a burst of pictures', async () => {
  const { send, paintSvg, receivePainted } = pictureFrame();
  const images = Array.from({ length: 700 }, (_, n) => `picture-${n}`);
  const results = images.map((image) => paintSvg(image));
  expect(send).toHaveBeenCalledTimes(16);
  // An out-of-order failure frees one slot. A repeated reply frees none.
  const failed = send.mock.calls[3][1].id;
  receivePainted({ id: failed, painted: null });
  receivePainted({ id: failed, painted: null });
  receivePainted({ id: -1, painted: null });
  expect(send).toHaveBeenCalledTimes(17);
  results.push(paintSvg('added later'));
  expect(send).toHaveBeenCalledTimes(17);
  let replies = 1;
  for (let index = 0; index < results.length; index++) {
    if (index === 3) continue;
    const [type, request] = send.mock.calls[index];
    expect(type).toBe('paint');
    receivePainted({ id: request.id, painted: request.svg });
    replies += 1;
    expect(send.mock.calls.length - replies).toBeLessThanOrEqual(16);
  }
  expect(send).toHaveBeenCalledTimes(results.length);
  await expect(Promise.all(results)).resolves.toEqual([
    ...images.map((image, index) => (index === 3 ? null : image)),
    'added later',
  ]);
});

it('falls back when the picture queue fills and accepts work again as it drains', async () => {
  const { send, paintSvg, receivePainted } = pictureFrame();
  for (let index = 0; index < 1024; index++) void paintSvg(String(index));
  await expect(paintSvg('overflow')).resolves.toBeNull();
  receivePainted({ id: send.mock.calls[0][1].id, painted: null });
  const later = paintSvg('new');
  for (let index = 1; index < 1025; index++) {
    const { id, svg } = send.mock.calls[index][1];
    receivePainted({ id, painted: svg });
  }
  await expect(later).resolves.toBe('new');
});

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
    [['12.05.2026', '4.512', '3.278'], 'en', [12052026, 4512, 3278]],
    [['192.168.100.200', '4,500'], 'en', [192168100200, 4500]],
    [['(5%)', '(120) €'], 'en', [-5, -120]],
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

  it.each([
    [['Total', 'A', 'B'], 'A, B'],
    [['A', 'B', 'Grand total: 2026'], 'A, B'],
    [['A', 'B', 'Gesamtsumme'], 'A, B'],
    [['Итого', 'A', 'B'], 'A, B'],
    [['A', 'B', '合計 (円)'], 'A, B'],
    [['TotalEnergies', 'Shell', 'BP'], 'TotalEnergies, Shell, BP'],
    [['Sumitomo', 'Summer', 'Sum'], 'Sumitomo, Summer'],
    [['Total capacity', 'Needed', 'Free'], 'Total capacity, Needed, Free'],
  ])('leaves out only a row that is a total: %j', (names, drawn) => {
    const data = read(
      table('bars', ['Name', 'Fee'], ...names.map((name) => [name, 5])),
    );
    expect(data.rows.map((one) => one.name).join(', ')).toBe(drawn);
  });

  it.each([
    ['Jan, Feb', ['Jan', 4], ['Feb', 5], ['Total YTD', 9]],
    ['Miete, Strom', ['Miete', 4], ['Strom', 5], ['Gesamtkosten', 9]],
    ['Total fees, Rent, Tax', ['Total fees', 9], ['Rent', 4], ['Tax', 5]],
    ['Paid, Open, Total hours', ['Paid', 4], ['Open', 5], ['Total hours', 7]],
    [
      'Total 24, Total 25, Total 26',
      ['Total 24', 4],
      ['Total 25', 5],
      ['Total 26', 7],
    ],
  ])('draws the rows %s and no sum of them', (names, ...rows) => {
    const data = read(table('bars', ['Name', 'Fee'], ...rows));
    expect(data.rows.map((one) => one.name).join(', ')).toBe(names);
  });

  it('leaves out only a column that is a total', () => {
    const names = (kind: string, last: string, ...rows: number[][]) =>
      read(
        table(
          kind,
          ['Row', 'A', 'B', last],
          ...rows.map((row) => ['x', ...row]),
        ),
      ).series.map((one) => one.name);
    const rows = [
      [1, 2, 3],
      [3, 4, 7],
    ];
    expect(names('grouped', 'Total fees', ...rows)).toEqual(['A', 'B']);
    expect(names('grouped', 'C', ...rows)).toEqual(['A', 'B', 'C']);
    expect(names('stacked', 'All', ...rows)).toEqual(['A', 'B']);
    expect(names('stacked', 'C', rows[0])).toEqual(['A', 'B', 'C']); // chance
  });

  it.each([
    ['de', ['1,4 Mio. €', '2,8 Mio. €'], '4.200.000 €'],
    ['de', ['1,4 Millionen €', '2,8 Millionen €'], '4.200.000 €'],
    ['en', ['$1.4 million', '$2.8 million'], '$4,200,000'],
    ['en', ['1.4M EUR', '2.8M EUR'], '4,200,000 EUR'],
    ['ru', ['1,4 млн руб.', '2,8 млн руб.'], '4\u00a0200\u00a0000 руб.'],
    ['ja', ['140万円', '280万円'], '4,200,000円'],
  ])('writes a total in full, in %s: %j', (lang, cells, total) => {
    const html = table('bars', ['A', 'B'], ...cells.map((cell) => ['x', cell]));
    const data = read(html.replace('<table', `<table lang="${lang}"`));
    expect(data.write(4.2e6)).toBe(total);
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
    ['2025, 2026', ['2025', '2026', '+/-'], [3, 5, '+2'], [6, 4, '−2']],
    ['Año, Mes', ['Año', 'Mes', 'Diferencia'], [3, 5, '+2'], [6, 9, '+3']],
    ['A, B, C', ['A', 'B', 'C'], [3, 5, 2], [6, 7, 1]],
    ['Fee', ['Fee', 'Quarter'], [4200, 'Q1'], [4700, 'Q2']],
    ['Fee', ['Fee', 'Δ'], ['4,200', '—'], ['5,300', '+1,100']],
    ['Fund A, Fund B', ['Fund A', 'Fund B'], ['+12%', '3%'], ['-5%', '4%']],
    ['Fund A, Fund B', ['Fund A', 'Fund B'], ['+2%', '-3%'], ['-5%', '-4%']],
    [
      'Change 2025, Change 2026',
      ['Change 2025', 'Change 2026'],
      ['+2%', '-3%'],
      ['-5%', '-4%'],
    ],
    ['Wage change, Inflation', ['Wage change', 'Inflation'], ['+3%', '2%']],
    ['Sales, Variable costs', ['Sales', 'Variable costs'], [100, -60]],
    ['Sales, Exchange loss', ['Sales', 'Exchange loss'], [100, -6]],
    ['Price', ['Price', 'IndexChange'], [100, '+6']],
    ['Basic, Plus, Premium', ['Basic', 'Plus', 'Premium'], [10, 20, 30]],
    ['Q1, Q2', ['Q1', 'Q2', 'Total (EUR)'], [4, 5, 10], [6, 7, 14]],
  ])('draws %s and no change, quarter or total', (names, head, ...rows) => {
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

describe('the rows of a CSV file', () => {
  const tableOf = (rows: string[][], lang: string) => {
    const [head, ...body] = rows.map((cells, i) =>
      cells.map((cell) => (i ? `<td>${cell}</td>` : `<th>${cell}</th>`)),
    );
    const page = new DOMParser().parseFromString(
      `<table data-chart="bars" lang="${lang}"><thead><tr>${head.join('')}</thead><tbody>${body
        .map((cells) => `<tr>${cells.join('')}</tr>`)
        .join('')}</table>`,
      'text/html',
    );
    return page.querySelector('table') as Element;
  };
  /** A column of a table in `lang`, as the file has it. */
  const column = (lang: string, name: string, ...cells: string[]) =>
    frame
      .plainRows(
        tableOf([['', name], ...cells.map((cell, i) => [`r${i}`, cell])], lang),
      )
      .map((row) => row[1]);

  it.each<[string, string[], string[]]>([
    ['en', ['4,500', '4,500.50', '900'], ['4500', '4500.50', '900']],
    ['de', ['18.400', '12.150', '4,5'], ['18400', '12150', '4.5']],
    ['de', ['18.400', '900'], ['18400', '900']],
    ['de', ['18,400', '900'], ['18400', '900']],
    ['fr', ['1 234,5', '1\u202f234'], ['1234.5', '1234']],
    ['de-CH', ["12'500", '12’500'], ['12500', '12500']],
    ['en', ['12,34,567', '1,234,567.89'], ['1234567', '1234567.89']],
    [
      'en',
      ['−12.5', '-3', '(1,200)', '+1,100'],
      ['-12.5', '-3', '-1200', '+1100'],
    ],
    ['en', ['.5', '0', '0.125'], ['0.5', '0', '0.125']],
    ['en', ['1 234 567', '4 500'], ['1234567', '4500']],
    ['fr', ['800 555 123'], ['800555123']],
    ['de', ['1.200.500.000', '1.234.567'], ['1200500000', '1234567']],
    ['en', ['4.512', '12.05.2026'], ['4512', '12.05.2026']],
  ])('writes the numbers of a table in %s plainly: %j', (lang, cells, plain) =>
    expect(column(lang, 'Fee', ...cells)).toEqual(['Fee', ...plain]),
  );

  it.each([
    'Jan',
    'Q1',
    '2026',
    '30 days',
    '1,200 kg',
    '4.2k',
    '12.05.2026',
    '2026-05-12',
    '12:30',
    '0012',
    '030 123 456',
    '12345678901234567890',
    '1,200–1,500',
    '~4,500',
    '1)',
    'INV 1001',
    '192.168.100.200',
    '10.20.30.100',
    '10.0.0.1',
    '1.10.100',
    '800 555 123',
    '+49 170 123 456',
    '—',
    '',
  ])('leaves %j as it is written', (cell) => {
    expect(column('en', 'Fee', cell, '4,500')).toEqual(['Fee', cell, '4500']);
    // Also as the name of a row.
    const rows = frame.plainRows(
      tableOf(
        [
          ['', 'Fee'],
          [cell, '4,500'],
        ],
        'en',
      ),
    );
    expect(rows[1]).toEqual([cell, '4500']);
  });

  it.each(['4,500', '1.200', '2,026', '€5'])(
    'leaves the name of a row as it is written: %j',
    (name) =>
      expect(
        frame.plainRows(
          tableOf(
            [
              ['Plan', 'Fee'],
              [name, '4,500'],
            ],
            'en',
          ),
        ),
      ).toEqual([
        ['Plan', 'Fee'],
        [name, '4500'],
      ]),
  );

  it.each<[string, string, string[], string[]]>([
    ['en', 'Fee', ['EUR 4,500', 'EUR 900'], ['Fee (EUR)', '4500', '900']],
    ['de', 'Gebühr', ['4.500 €', '−900 €'], ['Gebühr (€)', '4500', '-900']],
    ['en', 'Share', ['38%', '+6.5%', '—'], ['Share (%)', '38', '+6.5', '—']],
    ['en', 'Fee, EUR', ['EUR 4,500', '—'], ['Fee, EUR', '4500', '—']],
    ['en', '', ['€5', '€6'], ['(€)', '5', '6']],
    ['sv', 'Skrot', ['4 500 kr'], ['Skrot (kr)', '4500']],
    ['da', 'Gebyr', ['4.500 kr.', '900 kr.'], ['Gebyr (kr.)', '4500', '900']],
    ['ru', 'Цена', ['1 234 р.'], ['Цена (р.)', '1234']],
    ['en', 'Share', ['(5%)', '12%'], ['Share (%)', '-5', '12']],
    ['en', 'Fee', ['(120) €', '(€5)'], ['Fee (€)', '-120', '-5']],
    // One heading can't name them.
    ['en', 'Fee', ['€4,500', '$-3,200', '7'], ['Fee', '€4500', '$-3200', '7']],
  ])(
    'keeps the currency or percent sign, in %s: %s %j',
    (lang, name, cells, file) =>
      expect(column(lang, name, ...cells)).toEqual(file),
  );

  it('keeps the sign in the cell when no heading stands above it', () => {
    const page = new DOMParser().parseFromString(
      `<table><tr><td>Jan<td>€4,500<td>€1,200</table>
      <table><tr><th>Name<th colspan=2>Fee<th>Share<tr><td>Jan<td>€4,500<td>€1,200<td>38%</table>`,
      'text/html',
    );
    expect(
      [...page.querySelectorAll('table')].map((table) =>
        frame.plainRows(table).at(-1),
      ),
    ).toEqual([
      ['Jan', '€4500', '€1200'],
      ['Jan', '€4500', '€1200', '38%'],
    ]);
  });

  it.each([
    [
      'a total over two columns',
      '<tr><th>Lane<th>Carrier<th>Fee<tr><td>A<td>Baltic<td>€4,500<tfoot><tr><td colspan=2>Total<td>€7,500',
      [
        ['Lane', 'Carrier', 'Fee (€)'],
        ['A', 'Baltic', '4500'],
        ['Total', '€7500'],
      ],
    ],
    [
      'a name over two rows',
      '<tr><th>Quarter<th>Month<th>Fee<tr><td rowspan=2>Q1<td>Jan<td>€4,500<tr><td>Feb<td>€900',
      [
        ['Quarter', 'Month', 'Fee'],
        ['Q1', 'Jan', '€4500'],
        ['Feb', '€900'],
      ],
    ],
  ])('names no wrong column after %s', (_, rows, file) => {
    const page = new DOMParser().parseFromString(
      `<table lang=en>${rows}</table>`,
      'text/html',
    );
    expect(frame.plainRows(page.querySelector('table') as Element)).toEqual(
      file,
    );
  });

  it.each<[string, string[][]]>([
    [
      'en',
      [
        ['Q1', '4,500', '€1,200.5'],
        ['Q2', '−6,000', '€900'],
      ],
    ],
    [
      'de',
      [
        ['Jan', '18.400', '−3,5 %'],
        ['Feb', '12.150', '38 %'],
      ],
    ],
    [
      'de',
      [
        ['Jan', '4,200', '1.085'],
        ['Feb', '900', '1.092'],
      ],
    ],
    [
      'fr',
      [
        ['mai', '1 234,5', '50'],
        ['juin', '(2 100)', '70'],
      ],
    ],
  ])('gives back the values of the chart, in %s: %j', (lang, rows) => {
    const table = tableOf([['', 'A', 'B'], ...rows], lang);
    const file = checkedExport('csv', frame.plainRows(table)) as string;
    const [, ...lines] = file
      .split('\n')
      .map((line) => JSON.parse(`[${line}]`));
    // One of the two columns can be a percentage, which the chart leaves out.
    frame
      .chartData(table)
      .series.forEach(({ values }, i) =>
        expect(lines.map((cells) => Number(cells[i + 1]))).toEqual(values),
      );
  });
});
