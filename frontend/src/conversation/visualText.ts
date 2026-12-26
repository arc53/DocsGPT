/** What a visual says, as the server reads it (`docsgpt/visuals/text.py`). */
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

/** What a visual says, as Markdown, for copying an answer. */
export function visualMarkdown(blocks: VisualBlock[]): string {
  return blocks
    .flatMap((block) => {
      // No heading, and no start of a stretch of code.
      if (block.kind === 'text')
        return [plainText(block.text).replace(/^(?=#+( |$)|~~~)/, '\\')];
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
