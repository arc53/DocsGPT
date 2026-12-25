export type VisualBlock =
  | { kind: 'text'; text: string }
  | { kind: 'table'; rows: { text: string; head: boolean }[][] };

const MAX_BLOCKS = 200;
const MAX_ROWS = 200;
const MAX_CELLS = 20;

const INLINE =
  /^(a|abbr|b|bdi|bdo|br|cite|code|em|i|kbd|mark|output|q|s|small|span|strong|sub|sup|time|u|var)$/;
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
      !INLINE.test(node.localName) || node.matches('.steps > li > small');
    if (isBlock) endLine();
    node.childNodes.forEach(walk);
    if (isBlock) endLine();
  };
  walk(page.body);
  endLine();
  return blocks;
}

/**
 * `visualText` as Markdown, for copying an answer. Not for showing it: the text
 * is a stranger's, and a picture it names would be loaded.
 */
export function visualMarkdown(html: string): string {
  return visualText(html)
    .map((block) => {
      if (block.kind === 'text') return block.text;
      const [head, ...rows] = block.rows.map(
        (row) =>
          `| ${row.map(({ text }) => text.replace(/\|/g, '\\|')).join(' | ')} |`,
      );
      const rule = `|${block.rows[0].map(() => ' --- |').join('')}`;
      return [head, rule, ...rows].join('\n');
    })
    .join('\n\n');
}
