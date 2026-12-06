import { describe, expect, it } from 'vitest';

import { countDiffChanges, diffText, type DiffPart } from './textDiff';

/** The parts as `=same`, `-del`, `+ins` strings, easy to read in a failure. */
const show = (parts: DiffPart[]) =>
  parts.map((p) => `${{ same: '=', del: '-', ins: '+' }[p.kind]}${p.text}`);

/** Both sides rebuilt from the parts. */
const sides = (parts: DiffPart[]) => ({
  before: parts
    .filter((p) => p.kind !== 'ins')
    .map((p) => p.text)
    .join(''),
  after: parts
    .filter((p) => p.kind !== 'del')
    .map((p) => p.text)
    .join(''),
});

describe('diffText', () => {
  it('returns one same part for equal texts', () => {
    expect(show(diffText('a\nb\n', 'a\nb\n'))).toEqual(['=a\nb\n']);
  });

  it('returns nothing for two empty texts', () => {
    expect(diffText('', '')).toEqual([]);
  });

  it('marks a changed word inside a line, keeping the rest', () => {
    const parts = diffText(
      '# T\n\n- Two sailings, 40-hour transit.\n',
      '# T\n\n- Two sailings, 38-hour transit.\n',
    );
    expect(show(parts)).toEqual([
      '=# T\n\n- Two sailings, ',
      '-40-hour',
      '+38-hour',
      '= transit.\n',
    ]);
  });

  it('marks an added line whole', () => {
    const parts = diffText('a\nc\n', 'a\nb\nc\n');
    expect(show(parts)).toEqual(['=a\n', '+b\n', '=c\n']);
  });

  it('marks a removed line whole', () => {
    expect(show(diffText('a\nb\nc\n', 'a\nc\n'))).toEqual([
      '=a\n',
      '-b\n',
      '=c\n',
    ]);
  });

  it('handles a text without a final newline', () => {
    const parts = diffText('one two', 'one three');
    expect(show(parts)).toEqual(['=one ', '-two', '+three']);
  });

  it('rebuilds both texts from its parts', () => {
    const before = 'alpha beta\ngamma\n\ndelta epsilon\nzeta';
    const after = 'alpha BETA\n\ndelta epsilon eta\nnew line\nzeta';
    expect(sides(diffText(before, after))).toEqual({ before, after });
  });

  it('falls back to whole blocks for a very large change and still rebuilds both texts', () => {
    const before = Array.from({ length: 3000 }, (_, i) => `old ${i}`).join(
      '\n',
    );
    const after = Array.from({ length: 3000 }, (_, i) => `new ${i}`).join('\n');
    const parts = diffText(before, after);
    expect(sides(parts)).toEqual({ before, after });
  });
});

describe('countDiffChanges', () => {
  it('counts each run of removed and added text once', () => {
    const parts = diffText('a 1 b\nkeep\nc 2 d\n', 'a 9 b\nkeep\nc 8 d\nnew\n');
    expect(countDiffChanges(parts)).toBe(3);
  });

  it('is zero for equal texts', () => {
    expect(countDiffChanges(diffText('x', 'x'))).toBe(0);
  });
});
