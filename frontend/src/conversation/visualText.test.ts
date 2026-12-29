import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

import samples from './visualText.samples.json';
import { type VisualBlock, visualMarkdown } from './visualText';

// The server's test of the same rules reads these too, and their pages.
it.each(samples.filter((sample) => sample.markdown))(
  'as Markdown: $name',
  ({ blocks, markdown }) => {
    expect(visualMarkdown(blocks as VisualBlock[])).toBe(markdown);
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

it.each(samples.filter((sample) => sample.name.includes('marks and signs')))(
  'reads the same as Markdown: $name',
  ({ blocks }) => {
    const page = document.createElement('div');
    page.innerHTML = renderToStaticMarkup(
      createElement(
        Markdown,
        { remarkPlugins: [remarkGfm] },
        visualMarkdown(blocks as VisualBlock[]),
      ),
    );
    expect(page.querySelector('em,strong,del,hr,li,blockquote')).toBeNull();
    expect(
      [...page.querySelectorAll('p,th')].map((part) => part.textContent),
    ).toEqual(
      (blocks as VisualBlock[]).flatMap((block) =>
        block.kind === 'text'
          ? [block.text]
          : block.rows.flat().map((cell) => cell.text),
      ),
    );
  },
);

it('keeps the lines of a timeline apart, whatever signs they are', () => {
  const name = 'makes no heading, table or line';
  const { blocks } = samples.find((sample) => sample.name.startsWith(name))!;
  const page = document.createElement('div');
  page.innerHTML = renderToStaticMarkup(
    createElement(
      Markdown,
      { remarkPlugins: [remarkGfm] },
      visualMarkdown(blocks as VisualBlock[]),
    ),
  );
  expect(page.children).toHaveLength(1);
  expect(page.querySelectorAll('p > br')).toHaveLength(5);
  expect(page.textContent).toBe(blocks[0].text);
});

it('writes no Markdown for a table without cells', () => {
  expect(
    visualMarkdown([
      { kind: 'table', rows: [] },
      { kind: 'table', rows: [[], [{ text: 'Jan', head: true }]] },
    ]),
  ).toBe('| Jan |\n| --- |');
});
