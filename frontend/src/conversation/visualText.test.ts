import samples from './visualText.samples.json';
import { visualMarkdown, visualText } from './visualText';

// The server's test of the same rules reads these too. The DOM of the tests
// builds the marked ones in another way than browsers do.
it.each(samples.filter((sample) => !sample.onlyInBrowsers))(
  '$name',
  ({ html, blocks }) => {
    expect(visualText(html)).toEqual(blocks);
  },
);

const TABLE = `<table data-chart="columns">
  <caption>Late fees <small>EUR, 2026</small></caption>
  <thead><tr><th>Carrier</th><th>Fee</th></tr></thead>
  <tr><td>A | B</td><td>4,200</td></tr></table>`;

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
