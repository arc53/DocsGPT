import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import SourceMarkdown from './SourceMarkdown';

// A graph citation's quote is stored with whitespace runs collapsed, and may
// keep the chunk's inline markdown, so it is found across both.
const marks = (content: string, highlight: string | string[]) => {
  const host = document.createElement('div');
  host.innerHTML = renderToStaticMarkup(
    <SourceMarkdown content={content} highlight={highlight} />,
  );
  return [...host.querySelectorAll('mark')].map((mark) => mark.textContent);
};

describe('SourceMarkdown highlight, tolerant', () => {
  it('finds a quote across a line break of the chunk', () => {
    expect(
      marks(
        'Halvorsen has bought\nfreight from Meridian since 2023.',
        'Halvorsen has bought freight from Meridian',
      ).join(''),
    ).toBe('Halvorsen has bought\nfreight from Meridian');
  });

  it('finds a quote that keeps the markdown across the formatting', () => {
    expect(
      marks(
        'Halvorsen has bought freight from **Meridian** since 2023.',
        'Halvorsen has bought freight from **Meridian**',
      ),
    ).toEqual(['Halvorsen has bought freight from ', 'Meridian']);
  });

  it('finds a plain quote across formatting and a link', () => {
    expect(
      marks(
        'Bought from _Meridian_ via [Duisport](https://example.com) today.',
        'from Meridian via Duisport',
      ),
    ).toEqual(['from ', 'Meridian', ' via ', 'Duisport']);
  });

  it('finds a quote whose link keeps its markdown', () => {
    expect(
      marks(
        'Bought via [Duisport](https://example.com) today.',
        'via [Duisport](https://example.com) today',
      ).join(''),
    ).toBe('via Duisport today');
  });

  it('finds a quote across a paragraph break', () => {
    expect(marks('One two.\n\nThree four.', 'two. Three').join('')).toBe(
      'two.Three',
    );
  });

  it('marks the first term found, then no other', () => {
    expect(
      marks('Halvorsen buys freight from Meridian.', [
        'buys freight',
        'Halvorsen',
      ]),
    ).toEqual(['buys freight']);
  });

  it('falls back to the next term when the first is not found', () => {
    expect(
      marks('Halvorsen buys freight from Meridian.', [
        'a quote the chunk no longer says',
        'Halvorsen',
      ]),
    ).toEqual(['Halvorsen']);
  });

  it('falls back when the first term is only found in code', () => {
    expect(
      marks('Halvorsen runs `npm ci` daily.', ['npm ci', 'Halvorsen']),
    ).toEqual(['Halvorsen']);
  });

  it('never matches part of a term inside code', () => {
    expect(marks('Run `npm ci` first.', 'Run npm ci first')).toEqual([
      'Run ',
      ' first',
    ]);
  });
});
