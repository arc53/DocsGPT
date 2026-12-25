import { visualMarkdown, visualText } from './visualText';

const text = (value: string) => ({ kind: 'text', text: value });

it('gives the text by lines, without scripts, styles and hidden parts', () => {
  expect(
    visualText(`<style>p{color:red}</style><h2>Late <b>fees</b></h2>
      <p>One<br>two</p><p hidden>secret</p><svg><text>12</text></svg>
      <div>Loose<p>Inner</p>end</div><script>alert(1)</script>`),
  ).toEqual(['Late fees', 'One two', 'Loose', 'Inner', 'end'].map(text));
});

it('keeps a label apart from its number', () => {
  expect(
    visualText('<div class="stat"><span>Late fee</span><b>€420</b></div>'),
  ).toEqual([text('Late fee: €420')]);
});

const TABLE = `<table data-chart="columns">
  <caption>Late fees <small>EUR, 2026</small></caption>
  <thead><tr><th>Carrier</th><th>Fee</th></tr></thead>
  <tr><td>A | B</td><td>4,200</td></tr></table>`;

it('gives a table with its caption', () => {
  expect(visualText(TABLE)).toEqual([
    text('Late fees, EUR, 2026'),
    {
      kind: 'table',
      rows: [
        [
          { text: 'Carrier', head: true },
          { text: 'Fee', head: true },
        ],
        [
          { text: 'A | B', head: false },
          { text: '4,200', head: false },
        ],
      ],
    },
  ]);
});

it('leaves out a table that a script would fill', () => {
  expect(visualText('<table><tr><th>A</th><th>B</th></tr></table>')).toEqual(
    [],
  );
});

it('never gives markup', () => {
  const [block] = visualText('<p>&lt;img src=x onerror=alert(1)&gt;</p>');
  expect(block).toEqual(text('<img src=x onerror=alert(1)>'));
});

it('writes Markdown for copying', () => {
  expect(visualMarkdown(`<p>Fees</p>${TABLE}`)).toBe(
    [
      'Fees',
      '',
      'Late fees, EUR, 2026',
      '',
      '| Carrier | Fee |',
      '| --- | --- |',
      '| A \\| B | 4,200 |',
    ].join('\n'),
  );
});
