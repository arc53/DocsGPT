/**
 * What a visual says, as the server reads it (`docsgpt/visuals/text.py`). A
 * timeline is one text with a line for its title and for each step.
 */
export type VisualBlock =
  | { kind: 'text'; text: string }
  | { kind: 'table'; rows: { text: string; head: boolean }[][] };

/**
 * A line of a visual's text as Markdown that reads the same. The text is a
 * stranger's: it must not become a picture, a link or markup where the Markdown
 * is shown. An address is code, as a program links one even when it is escaped.
 */
const plainText = (line: string) =>
  line
    .split(' ')
    .map((word) =>
      /:\/\/|www\.|@./i.test(word)
        ? `\`${word.replace(/[`|]/g, encodeURIComponent)}\``
        : word.replace(/[\\`[]|<(?=[a-z/!?])/gi, '\\$&'),
    )
    .join(' ');

/**
 * A line as Markdown: no heading, no start of a stretch of code, and no signs
 * that would make a heading or a table of the line above.
 */
const textMarkdown = (line: string) =>
  plainText(line).replace(/^(?=#+( |$)|~~~|[-=:| ]+$)/, '\\');

/** What a visual says, as Markdown, for copying an answer. */
export function visualMarkdown(blocks: VisualBlock[]): string {
  return blocks
    .flatMap((block) => {
      // Two spaces at its end keep a line apart from the next one, and a reader
      // of the plain text sees none.
      if (block.kind === 'text')
        return [block.text.split('\n').map(textMarkdown).join('  \n')];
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
