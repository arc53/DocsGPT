/** One run of a diff: text both sides share, or text only the before (`del`) or after (`ins`) side has. */
export type DiffPart = { kind: 'same' | 'del' | 'ins'; text: string };

/** A {@link diffText} result. */
export interface TextDiff {
  /** The parts in reading order, adjacent parts of one kind merged. */
  parts: DiffPart[];
  /**
   * The changed lines were too many, or too different, to compare line by
   * line: they show removed, then added, whole.
   */
  whole: boolean;
  /** The comparison steps spent: about {@link DIFF_BUDGET} at most. */
  work: number;
}

/**
 * The most comparison steps one diff may take, lines and words together, so
 * a large or very different page never freezes the tab. Past it, lines still
 * to compare word by word show as whole lines removed then added.
 */
export const DIFF_BUDGET = 3_000_000;

/** The most steps one run of changed lines may take word by word. */
const BLOCK_BUDGET = 300_000;

/** The text with every CRLF or lone CR line end as LF. */
const toLf = (text: string): string => text.replace(/\r\n?/g, '\n');

/** Lines with their newline kept, so the parts join back into the text. */
const splitLines = (text: string): string[] =>
  text.match(/[^\n]*\n|[^\n]+/g) ?? [];

/** Words and the whitespace between them, each its own token. */
const splitWords = (text: string): string[] => text.match(/\s+|\S+/g) ?? [];

function push(parts: DiffPart[], kind: DiffPart['kind'], text: string) {
  if (!text) return;
  const last = parts[parts.length - 1];
  if (last && last.kind === kind) last.text += text;
  else parts.push({ kind, text });
}

/** The steps a diff may still take, shared by its lines and words. */
interface Budget {
  left: number;
  spent: number;
}

/**
 * The step that reaches diagonal `k` (x − y) at edit distance `d`, from the
 * furthest points of `d − 1` (`at(k)`, −1 where none): down from `k + 1` (an
 * added token, x kept) or right from `k − 1` (a removed token, x + 1),
 * whichever goes further and stays inside both lists. Null when neither does.
 */
function step(
  at: (k: number) => number,
  d: number,
  k: number,
  n: number,
  m: number,
): { x: number; from: number } | null {
  let x = -1;
  let from = 0;
  if (k < d) {
    const c = at(k + 1);
    if (c >= 0 && c - k <= m) {
      x = c;
      from = k + 1;
    }
  }
  if (k > -d) {
    const c = at(k - 1);
    if (c >= 0 && c + 1 <= n && c + 1 > x) {
      x = c + 1;
      from = k - 1;
    }
  }
  return x < 0 ? null : { x, from };
}

/**
 * The longest common subsequence of two token lists, from a full table (n ×
 * m steps): cheap when one list is short, where {@link myersScript} is not.
 */
function lcsScript(a: string[], b: string[]): DiffPart[] {
  const n = a.length;
  const m = b.length;
  const width = m + 1;
  // table[i * width + j]: the LCS length of a[i:] and b[j:].
  const table = new Uint32Array((n + 1) * width);
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      table[i * width + j] =
        a[i] === b[j]
          ? table[(i + 1) * width + j + 1] + 1
          : Math.max(table[(i + 1) * width + j], table[i * width + j + 1]);
    }
  }
  const script: DiffPart[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      script.push({ kind: 'same', text: a[i] });
      i += 1;
      j += 1;
    } else if (table[(i + 1) * width + j] >= table[i * width + j + 1]) {
      script.push({ kind: 'del', text: a[i] });
      i += 1;
    } else {
      script.push({ kind: 'ins', text: b[j] });
      j += 1;
    }
  }
  for (; i < n; i += 1) script.push({ kind: 'del', text: a[i] });
  for (; j < m; j += 1) script.push({ kind: 'ins', text: b[j] });
  return script;
}

/**
 * A shortest edit script of two token lists: shared tokens `same`, the rest
 * `del` (before only) or `ins` (after only). A full table when it fits in
 * the steps allowed, else Myers' diff, whose cost grows with the number of
 * edits rather than the lists' product. Null when it would take more than
 * `cap` steps or the budget left; the steps taken are spent either way.
 */
function editScript(
  a: string[],
  b: string[],
  budget: Budget,
  cap: number,
): DiffPart[] | null {
  const limit = Math.min(cap, budget.left);
  const cells = (a.length + 1) * (b.length + 1);
  if (cells <= limit) {
    budget.left -= cells;
    budget.spent += cells;
    return lcsScript(a, b);
  }
  return myersScript(a, b, budget, limit);
}

/** {@link editScript} by Myers' O((n + m) · d) diff, in at most `limit` steps. */
function myersScript(
  a: string[],
  b: string[],
  budget: Budget,
  limit: number,
): DiffPart[] | null {
  const n = a.length;
  const m = b.length;
  let spent = 0;
  const offset = n + m + 1;
  // v[offset + k]: the furthest x reached on diagonal k so far, −1 for none.
  const v = new Int32Array(2 * offset + 1).fill(-1);
  // trace[d][k + d + 1]: v as step d began (diagonals −d − 1 to d + 1).
  const trace: Int32Array[] = [];
  let done = false;
  for (let d = 0; d <= n + m && !done; d += 1) {
    trace.push(v.slice(offset - d - 1, offset + d + 2));
    spent += 2 * d + 3;
    for (let k = -d; k <= d; k += 2) {
      let x: number;
      if (d === 0) x = 0;
      else {
        const next = step((j) => v[offset + j], d, k, n, m);
        if (!next) {
          v[offset + k] = -1;
          continue;
        }
        x = next.x;
      }
      let y = x - k;
      while (x < n && y < m && a[x] === b[y]) {
        x += 1;
        y += 1;
        spent += 1;
      }
      v[offset + k] = x;
      spent += 1;
      if (x >= n && y >= m) {
        done = true;
        break;
      }
      if (spent > limit) break;
    }
    if (!done && spent > limit) break;
  }
  budget.left -= spent;
  budget.spent += spent;
  if (!done) return null;
  // Walk back from the end, one edit per step, shared tokens between.
  const script: DiffPart[] = [];
  let x = n;
  let y = m;
  for (let d = trace.length - 1; d >= 0; d -= 1) {
    const k = x - y;
    let prevX = 0;
    let prevY = 0;
    let midX = 0;
    if (d > 0) {
      const row = trace[d];
      const prev = step((j) => row[j + d + 1], d, k, n, m)!;
      prevX = row[prev.from + d + 1];
      prevY = prevX - prev.from;
      midX = prev.from === k + 1 ? prevX : prevX + 1;
    }
    while (x > midX) {
      script.push({ kind: 'same', text: a[x - 1] });
      x -= 1;
      y -= 1;
    }
    if (d > 0) {
      if (midX === prevX) script.push({ kind: 'ins', text: b[prevY] });
      else script.push({ kind: 'del', text: a[prevX] });
      x = prevX;
      y = prevY;
    }
  }
  return script.reverse();
}

/** A changed block (removed lines, added lines) word by word, or as whole lines when too costly. */
function diffBlock(
  parts: DiffPart[],
  removed: string,
  added: string,
  budget: Budget,
) {
  const words =
    removed && added
      ? editScript(splitWords(removed), splitWords(added), budget, BLOCK_BUDGET)
      : null;
  if (!words) {
    push(parts, 'del', removed);
    push(parts, 'ins', added);
    return;
  }
  // Within a block, a word run's removed text comes before its added text.
  let del = '';
  let ins = '';
  for (const part of words) {
    if (part.kind === 'same') {
      push(parts, 'del', del);
      push(parts, 'ins', ins);
      del = '';
      ins = '';
      push(parts, 'same', part.text);
    } else if (part.kind === 'del') del += part.text;
    else ins += part.text;
  }
  push(parts, 'del', del);
  push(parts, 'ins', ins);
}

/**
 * How `after` differs from `before`: line by line, then word by word inside
 * each run of changed lines, so a one-word edit marks that word and not its
 * line. Joining the `same` and `del` parts gives `before`; the `same` and
 * `ins` parts give `after` (both with their line ends as LF). The work is bounded ({@link DIFF_BUDGET}): a run
 * of changed lines too costly to compare word by word shows as whole lines,
 * and changed lines too costly to compare at all show removed then added,
 * whole (`whole`).
 *
 * @param before The older text.
 * @param after The newer text.
 * @returns The parts, whether the lines were compared, and the steps spent.
 */
export function diffText(before: string, after: string): TextDiff {
  // Line ends evened out first: a version saved with CRLF against the same
  // text saved from the editor (LF) is no change.
  const a = splitLines(toLf(before));
  const b = splitLines(toLf(after));
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) {
    start += 1;
  }
  let endA = a.length;
  let endB = b.length;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA -= 1;
    endB -= 1;
  }
  const budget: Budget = { left: DIFF_BUDGET, spent: 0 };
  const parts: DiffPart[] = [];
  push(parts, 'same', a.slice(0, start).join(''));
  const middleA = a.slice(start, endA);
  const middleB = b.slice(start, endB);
  // Only added or only removed lines need no comparing.
  const script =
    middleA.length && middleB.length
      ? editScript(middleA, middleB, budget, DIFF_BUDGET)
      : [];
  const whole = script === null;
  const lines = script ?? [];
  if (whole || !lines.length) {
    push(parts, 'del', middleA.join(''));
    push(parts, 'ins', middleB.join(''));
  }
  let removed = '';
  let added = '';
  for (const line of lines) {
    if (line.kind === 'same') {
      diffBlock(parts, removed, added, budget);
      removed = '';
      added = '';
      push(parts, 'same', line.text);
    } else if (line.kind === 'del') removed += line.text;
    else added += line.text;
  }
  diffBlock(parts, removed, added, budget);
  push(parts, 'same', a.slice(endA).join(''));
  return { parts, whole, work: budget.spent };
}

/**
 * How many changes a diff holds: each run of removed and added text between
 * two shared runs counts once (a replaced word is one change, not two).
 *
 * @param parts A {@link diffText} result's parts.
 * @returns The count.
 */
export function countDiffChanges(parts: DiffPart[]): number {
  let count = 0;
  let inChange = false;
  for (const part of parts) {
    if (part.kind === 'same') inChange = false;
    else if (!inChange) {
      count += 1;
      inChange = true;
    }
  }
  return count;
}
