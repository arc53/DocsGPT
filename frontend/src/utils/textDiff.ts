/** One run of a diff: text both sides share, or text only the before (`del`) or after (`ins`) side has. */
export type DiffPart = { kind: 'same' | 'del' | 'ins'; text: string };

/**
 * The most cells an LCS table may have (lines × lines, or words × words in a
 * changed block): past it the block shows as removed then added, whole.
 */
const MAX_CELLS = 4_000_000;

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

/**
 * The longest common subsequence of two token lists as an edit script:
 * shared tokens `same`, the rest `del` (before only) then `ins` (after only).
 * Null when the table would be larger than {@link MAX_CELLS}.
 */
function lcsScript(a: string[], b: string[]): DiffPart[] | null {
  const n = a.length;
  const m = b.length;
  if ((n + 1) * (m + 1) > MAX_CELLS) return null;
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

/** A changed block (removed lines, added lines) word by word, or whole when too large. */
function diffBlock(parts: DiffPart[], removed: string, added: string) {
  const words =
    removed && added ? lcsScript(splitWords(removed), splitWords(added)) : null;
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
 * `ins` parts give `after`.
 *
 * @param before The older text.
 * @param after The newer text.
 * @returns The parts in reading order, adjacent parts of one kind merged.
 */
export function diffText(before: string, after: string): DiffPart[] {
  const a = splitLines(before);
  const b = splitLines(after);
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
  const parts: DiffPart[] = [];
  push(parts, 'same', a.slice(0, start).join(''));
  const middleA = a.slice(start, endA);
  const middleB = b.slice(start, endB);
  const lines = lcsScript(middleA, middleB) ?? [
    ...middleA.map((text): DiffPart => ({ kind: 'del', text })),
    ...middleB.map((text): DiffPart => ({ kind: 'ins', text })),
  ];
  let removed = '';
  let added = '';
  for (const line of lines) {
    if (line.kind === 'same') {
      diffBlock(parts, removed, added);
      removed = '';
      added = '';
      push(parts, 'same', line.text);
    } else if (line.kind === 'del') removed += line.text;
    else added += line.text;
  }
  diffBlock(parts, removed, added);
  push(parts, 'same', a.slice(endA).join(''));
  return parts;
}

/**
 * How many changes a diff holds: each run of removed and added text between
 * two shared runs counts once (a replaced word is one change, not two).
 *
 * @param parts A {@link diffText} result.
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
