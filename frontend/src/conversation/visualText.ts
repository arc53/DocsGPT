export type VisualBlock =
  | { kind: 'text'; text: string }
  | { kind: 'table'; rows: { text: string; head: boolean }[][] };

const MAX_BLOCKS = 200;
const MAX_ROWS = 200;
const MAX_CELLS = 20;

const INLINE =
  /^(a|abbr|b|bdi|bdo|br|cite|code|em|i|img|kbd|mark|output|q|s|small|span|strong|sub|sup|time|u|var)$/;

/** The name of a card or a step, with its text right behind it. */
const isName = (element: Element) =>
  element.matches('.card > :is(b, strong), .steps > li > :is(b, strong)') &&
  !element.previousElementSibling &&
  !element.previousSibling?.nodeValue?.trim() &&
  /^[^\p{Ll}\p{P}\s]/u.test(element.nextSibling?.nodeValue ?? '');

const oneLine = (text: string | null) =>
  (text ?? '').replace(/\s+/g, ' ').trim();

/**
 * What a visual says, as text and tables, for when it can't be drawn. Nothing
 * of its markup or scripts comes along, only their text.
 */
export function visualText(html: string): VisualBlock[] {
  const page = new DOMParser().parseFromString(html, 'text/html');
  page
    .querySelectorAll('script,style,template,noscript,svg,[hidden]')
    .forEach((element) => element.remove());
  // "Late fee: €420", not "Late fee€420"
  page.querySelectorAll('.stat > span').forEach((label) => label.append(': '));
  page.querySelectorAll('caption small').forEach((unit) => unit.prepend(', '));
  page.querySelectorAll('br').forEach((lineBreak) => lineBreak.append(' '));
  page
    .querySelectorAll('img')
    .forEach((picture) => picture.append(picture.alt));

  const blocks: VisualBlock[] = [];
  let line = '';
  const addText = (text: string) => {
    if (text) blocks.push({ kind: 'text', text });
  };
  const endLine = () => {
    addText(oneLine(line));
    line = '';
  };
  const walk = (node: Node) => {
    if (blocks.length >= MAX_BLOCKS) return;
    if (node.nodeType === Node.TEXT_NODE) line += node.nodeValue;
    if (!(node instanceof Element)) return;
    if (node instanceof HTMLTableElement) {
      endLine();
      if (!node.querySelector('td')) return; // a script would fill it
      addText(oneLine(node.caption?.textContent ?? '').replace(/ ,/g, ','));
      blocks.push({
        kind: 'table',
        rows: [...node.rows].slice(0, MAX_ROWS).map((row) =>
          [...row.cells].slice(0, MAX_CELLS).map((cell) => ({
            text: oneLine(cell.textContent),
            head: cell.localName === 'th',
          })),
        ),
      });
      return;
    }
    const isBlock =
      !INLINE.test(node.localName) ||
      node.matches('.steps > li > small') ||
      isName(node);
    if (isBlock) endLine();
    node.childNodes.forEach(walk);
    if (isBlock) endLine();
  };
  walk(page.body);
  endLine();
  return blocks;
}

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

/** What `visualText` read, as Markdown, for copying an answer. */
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
