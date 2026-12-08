import { describe, expect, it } from 'vitest';

import {
  countDiffChanges,
  DIFF_BUDGET,
  diffText as diffResult,
  type DiffPart,
} from './textDiff';

/** The parts alone, as most cases read them. */
const diffText = (before: string, after: string) =>
  diffResult(before, after).parts;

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

describe('diffText on large pages', () => {
  /** A seeded generator, so the random cases are the same on every run. */
  const random = (seed: number) => () => {
    seed = (seed * 1103515245 + 12345) % 2147483648;
    return seed / 2147483648;
  };

  /** The longest common subsequence's length, the plain way, for small lists. */
  const lcsLength = (a: string[], b: string[]) => {
    const row = new Array(b.length + 1).fill(0);
    for (let i = a.length - 1; i >= 0; i -= 1) {
      let diagonal = 0;
      for (let j = b.length - 1; j >= 0; j -= 1) {
        const below = row[j];
        row[j] = a[i] === b[j] ? diagonal + 1 : Math.max(row[j], row[j + 1]);
        diagonal = below;
      }
    }
    return row[0];
  };

  it('keeps every shared line of random edits to a long page, and rebuilds both texts', () => {
    // 2,000 lines a side: past the full table's size, so the edit-count diff runs.
    const next = random(7);
    const pick = () => `${'abcde'[Math.floor(next() * 5)]}\n`;
    for (let round = 0; round < 6; round += 1) {
      const a = Array.from({ length: 2000 }, pick);
      const b = [...a];
      for (let edit = 0; edit < 30; edit += 1) {
        const at = Math.floor(next() * b.length);
        const roll = next();
        if (roll < 0.34) b.splice(at, 1);
        else if (roll < 0.67) b.splice(at, 0, pick());
        else b[at] = pick();
      }
      // Edits at both ends too, so nothing is trimmed off before comparing.
      b[0] = 'x\n';
      b[b.length - 1] = 'y\n';
      const result = diffResult(a.join(''), b.join(''));
      expect(sides(result.parts)).toEqual({
        before: a.join(''),
        after: b.join(''),
      });
      // A run of changed lines shares no line with its other side, so only
      // its newlines match word by word: the kept letters are the kept lines.
      const shared = result.parts
        .filter((p) => p.kind === 'same')
        .reduce((sum, p) => sum + p.text.replace(/\s/g, '').length, 0);
      expect(shared).toBe(lcsLength(a, b));
      expect(result.whole).toBe(false);
    }
  });

  it('compares a long page with scattered edits line by line', () => {
    const lines = Array.from(
      { length: 4000 },
      (_, i) => `- item ${i} some words here ok\n`,
    );
    const before = lines.join('');
    const after = lines
      .map((l, i) => (i % 40 === 0 ? l.replace('some', 'other') : l))
      .join('');
    const result = diffResult(before, after);
    expect(result.whole).toBe(false);
    expect(countDiffChanges(result.parts)).toBe(100);
    expect(result.parts.find((p) => p.kind === 'del')?.text).toBe('some');
    expect(sides(result.parts)).toEqual({ before, after });
  });

  it('bounds the work on many long changed lines, marking them as whole lines', () => {
    // ~150 changed lines of ~1,000 words, each beside a kept line (about 735 KB).
    const word = (i: number, salt: string) => `w${salt}${i % 97}`;
    const lineA = (k: number) =>
      Array.from({ length: 999 }, (_, i) => word(i + k, 'a')).join(' ') + '\n';
    const lineB = (k: number) =>
      Array.from({ length: 999 }, (_, i) =>
        word(i + k, i % 2 ? 'a' : 'b'),
      ).join(' ') + '\n';
    const a: string[] = [];
    const b: string[] = [];
    for (let k = 0; k < 150; k += 1) {
      a.push(lineA(k), `same ${k}\n`);
      b.push(lineB(k), `same ${k}\n`);
    }
    const before = a.join('');
    const after = b.join('');
    const result = diffResult(before, after);
    expect(result.work).toBeLessThanOrEqual(DIFF_BUDGET * 1.01);
    expect(result.whole).toBe(false);
    // The kept lines between still read as kept; past the budget a changed
    // line shows removed then added whole, one change each.
    expect(countDiffChanges(result.parts)).toBeLessThan(150 * 50);
    expect(
      result.parts.some((p) => p.kind === 'del' && p.text === lineA(149)),
    ).toBe(true);
    expect(sides(result.parts)).toEqual({ before, after });
  });

  it('says when the changed lines were too many to compare, and still rebuilds both texts', () => {
    const before = Array.from({ length: 3000 }, (_, i) => `old ${i}\n`).join(
      '',
    );
    const after = Array.from({ length: 3000 }, (_, i) => `new ${i}\n`).join('');
    const result = diffResult(before, after);
    expect(result.whole).toBe(true);
    expect(result.work).toBeLessThanOrEqual(DIFF_BUDGET * 1.01);
    expect(show(result.parts)).toEqual([`-${before}`, `+${after}`]);
  });

  it('does not call a pure addition or removal too large to compare', () => {
    const lines = Array.from({ length: 5000 }, (_, i) => `line ${i}\n`).join(
      '',
    );
    expect(diffResult('', lines).whole).toBe(false);
    expect(diffResult(lines, 'top\n').whole).toBe(false);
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

describe('diffText line ends', () => {
  it('finds no change between CRLF and LF line ends of the same text', () => {
    const parts = diffText('a\r\nb\r\n', 'a\nb\n');
    expect(show(parts)).toEqual(['=a\nb\n']);
    expect(countDiffChanges(parts)).toBe(0);
  });

  it('marks only the real change in a CRLF text against an LF one', () => {
    const parts = diffText('one two\r\nkeep\r\n', 'one three\nkeep\n');
    expect(show(parts)).toEqual(['=one ', '-two', '+three', '=\nkeep\n']);
  });
});
