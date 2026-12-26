import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

import samples from './visualText.samples.json';
import { type VisualBlock, visualMarkdown, visualText } from './visualText';

// The server's test of the same rules reads these too. The DOM of the tests
// builds the marked ones in another way than browsers do.
it.each(samples.filter((sample) => !sample.onlyInBrowsers))(
  '$name',
  ({ html, blocks, markdown }) => {
    expect(visualText(html)).toEqual(blocks);
    if (markdown) expect(visualMarkdown(visualText(html))).toBe(markdown);
  },
);

it('writes Markdown that is read back as the same words, and nothing else', () => {
  const { blocks } = samples.find((sample) =>
    sample.name.includes('Markdown'),
  )!;
  const page = document.createElement('div');
  page.innerHTML = renderToStaticMarkup(
    createElement(
      Markdown,
      { remarkPlugins: [remarkGfm] },
      visualMarkdown(blocks as VisualBlock[]),
    ),
  );
  expect(page.querySelector('a,img,b,h1,pre')).toBeNull();
  expect([...page.querySelectorAll('p')].map((p) => p.textContent)).toEqual([
    '![x](/a.png) [y][z] `code` <b>b</b> C:\\',
    '# 9',
    '~~~',
    'a|b at https://a.example/%60c%7Cd, (www.a.example), c@a.example or @team',
  ]);
  expect(
    [...page.querySelectorAll('th,td')].map((cell) => cell.textContent),
  ).toEqual([
    '1 < 2',
    '',
    '',
    'a\\|b',
    '<img src=x>',
    'https://a.example/\\%7C',
  ]);
});

it('writes no Markdown for a table without cells', () => {
  expect(
    visualMarkdown([
      { kind: 'table', rows: [] },
      { kind: 'table', rows: [[], [{ text: 'Jan', head: true }]] },
    ]),
  ).toBe('| Jan |\n| --- |');
});
