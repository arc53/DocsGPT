/**
 * What a visual says, as the server reads it (`docsgpt/visuals/text.py`). A
 * timeline is one text with a line for its title and for each step.
 */
export type VisualBlock =
  | { kind: 'text'; text: string }
  | { kind: 'table'; rows: { text: string; head: boolean }[][] };

/**
 * A pair of these signs makes what is between them italic, bold or crossed out;
 * "3 * 4", "Fee*, VAT*", "a_b" and "~5-~10" stay.
 */
const PAIRS = {
  '*': /(\*[^\s*,]|(?<![a-zA-Z0-9])\*,).*\*/s,
  _: /(?<![a-zA-Z0-9_])_+[^\s_].*_/s,
  '~': /~[^\s~]([^~]*[^\s~])?~(?<![-–/]~(?=[0-9]))/,
};

/**
 * A visual's text as Markdown that reads the same. The text is a stranger's: it
 * must not become a picture, a link or markup where the Markdown is shown. An
 * address is code, as a program links one even when it is escaped.
 */
const plainText = (text: string) => {
  const signs = Object.entries(PAIRS)
    .filter(([, pair]) => pair.test(text))
    .map(([sign]) => sign)
    .join('');
  const markup = new RegExp(
    String.raw`[\\\`[${signs}]|<(?=[a-z/!?])|&(?=#?[a-z0-9]+;)`,
    'gi',
  );
  return text.replace(/[^ \n]+/g, (word) =>
    /:\/\/|www\.|@./i.test(word)
      ? `\`${word.replace(/[`|]/g, encodeURIComponent)}\``
      : word.replace(markup, '\\$&'),
  );
};

/**
 * Lines as Markdown: no heading, list or quote, no start of a stretch of code,
 * and no signs that would make a rule, or a heading or a table of the line above.
 * A list would count "3. May" and "17. May" as 3 and 4.
 */
const textMarkdown = (text: string) =>
  plainText(text)
    .replace(
      /^([0-9]{1,9}(?=[.)]( |$))|(?=#+( |$)|[-+*]( |$)|>|~~~|[-=:|_* ]+$))/gm,
      '$1\\',
    )
    // Two spaces at its end keep a line apart from the next one, and a reader
    // of the plain text sees none.
    .replace(/\n/g, '  \n');

/** What a visual says, as Markdown, for copying an answer. */
export function visualMarkdown(blocks: VisualBlock[]): string {
  return blocks
    .flatMap((block) => {
      if (block.kind === 'text') return [textMarkdown(block.text)];
      const rows = block.rows.filter((row) => row.length > 0);
      if (rows.length === 0) return [];
      // Cells past the first row's last one would be dropped.
      const width = Math.max(...rows.map((row) => row.length));
      const [head, ...others] = rows.map((row) => {
        const cells = row.map(({ text }) =>
          plainText(text).replace(/\|/g, '\\|'),
        );
        while (cells.length < width) cells.push('');
        return `| ${cells.join(' | ')} |`;
      });
      return [[head, `|${' --- |'.repeat(width)}`, ...others].join('\n')];
    })
    .join('\n\n');
}
