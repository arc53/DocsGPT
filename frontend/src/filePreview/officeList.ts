// Reads the lists in an Office file that say what its parts are. The browser's
// own parser can't give the page its turn. This one does, goes over the text
// once, whatever is in it, and gives up on what it doesn't know.

/** Gives the page its turn when it is time. */
export type Pause = () => Promise<void> | undefined;

/** What a list says of one part: a tag without its prefix, and its values. */
export type Row = { tag: string; values: Map<string, string> };

/** All that is kept. Anything else may be there and only has to be well formed. */
const TAGS = new Set(['Default', 'Override', 'Relationship']);
const VALUES = new Set([
  'ContentType',
  'Extension',
  'PartName',
  'Target',
  'Type',
]);

const SPACE = new Set(' \t\r\n');
const ENDS_NAME = new Set(' \t\r\n=/<>"\'&');
const NAME_START = /^[\p{L}_]/u;

/** The words every XML file knows. More of them would come from a DOCTYPE. */
const WORDS = new Map([
  ['amp', '&'],
  ['lt', '<'],
  ['gt', '>'],
  ['quot', '"'],
  ['apos', "'"],
]);
const NUMBER = /^#(?:x([\da-f]{1,8})|(\d{1,8}))$/i;

/** The rows of a list, in order. Rejects when the list isn't well formed. */
export async function readRows(xml: string, pause: Pause): Promise<Row[]> {
  const rows: Row[] = [];
  const open: string[] = [];
  let at = 0;

  const refuse = (): never => {
    throw new Error(`Not a list, at ${at}`);
  };
  /** Steps over `text` if it comes next. */
  const skip = (text: string) => {
    const isNext = xml.startsWith(text, at);
    if (isNext) at += text.length;
    return isNext;
  };
  const skipSpace = () => {
    while (SPACE.has(xml[at])) at += 1;
  };
  /** What comes before `end`. A search that finds nothing is the last one. */
  const upTo = (end: string) => {
    const from = at;
    const to = xml.indexOf(end, from);
    if (to < 0) refuse();
    at = to + end.length;
    return xml.slice(from, to);
  };
  const readName = () => {
    const from = at;
    while (at < xml.length && !ENDS_NAME.has(xml[at])) at += 1;
    const name = xml.slice(from, at);
    return NAME_START.test(name) ? name : refuse();
  };
  const readValue = () => {
    const quote = ['"', "'"].find(skip) ?? refuse();
    const value = upTo(quote);
    return value.includes('<') ? refuse() : value;
  };

  const readTag = async () => {
    const name = readName();
    const tag = name.slice(name.indexOf(':') + 1);
    const values = new Map<string, string>();
    if (TAGS.has(tag)) rows.push({ tag, values });
    for (;;) {
      await pause();
      const from = at;
      skipSpace();
      if (skip('/>')) return;
      if (skip('>')) {
        open.push(name);
        return;
      }
      if (at === from) refuse();
      const key = readName();
      skipSpace();
      if (!skip('=')) refuse();
      skipSpace();
      const value = readValue();
      if (!VALUES.has(key)) continue;
      if (values.has(key)) refuse();
      values.set(key, plain(value));
    }
  };

  for (;;) {
    await pause();
    // The text between the tags says nothing in these lists.
    at = xml.indexOf('<', at);
    if (at < 0) break;
    at += 1;
    if (skip('!--')) upTo('-->');
    else if (skip('![CDATA[')) upTo(']]>');
    else if (skip('?')) upTo('?>');
    else if (skip('/')) {
      if (readName() !== open.pop()) refuse();
      skipSpace();
      if (!skip('>')) refuse();
    } else await readTag();
  }
  if (open.length) refuse();
  return rows;
}

/** A value as it is meant: `&amp;` stands for one sign, a new line for a space. */
function plain(value: string): string {
  const [start, ...rest] = value.replace(/[\t\r\n]/g, ' ').split('&');
  const meant = rest.map((piece) => {
    const end = piece.indexOf(';');
    return character(piece.slice(0, Math.max(end, 0))) + piece.slice(end + 1);
  });
  return start + meant.join('');
}

function character(name: string): string {
  const [, hex, decimal] = NUMBER.exec(name) ?? [];
  const sign = hex
    ? String.fromCodePoint(parseInt(hex, 16))
    : decimal
      ? String.fromCodePoint(Number(decimal))
      : WORDS.get(name);
  if (!sign) throw new Error('A word that no list knows');
  return sign;
}
