// Which of our fonts an Office file needs. office-engine lays a file out as soon as it is open, and a font that comes
// later moves every line. So we look into the file first: it is a ZIP archive, and its XML names the fonts.

const LOADED_FONTS = {
  calibri: 'Carlito',
  'calibri light': 'Carlito',
  carlito: 'Carlito',
  cambria: 'Caladea',
  caladea: 'Caladea',
  arial: 'LiberationSans',
  helvetica: 'LiberationSans',
  'liberation sans': 'LiberationSans',
  'times new roman': 'LiberationSerif',
  'liberation serif': 'LiberationSerif',
  'courier new': 'LiberationMono',
  'liberation mono': 'LiberationMono',
};
// What office-engine takes for text without a font.
const USUAL_FONT = { docx: 'LiberationSerif', xlsx: 'Carlito', pptx: 'Carlito' };
const FONT_NAME = new RegExp(`["'](${Object.keys(LOADED_FONTS).join('|')})["']`, 'gi');

// Sheets hold no font names and can be huge. A list of fonts names those nobody uses too.
const PARTS_WITH_FONTS = /^(word|ppt|xl)\/(?!worksheets\/|fontTable|media\/|embeddings\/).*\.xml$/i;
// A small archive can unpack to gigabytes.
const MAX_PARTS = 2000;
const MAX_PART = 8e6;
const MAX_UNPACKED = 60e6;
const MAX_SEARCH_MS = 3000;

/** The names, places and packing of the files in a ZIP archive; none when it isn't one. */
const zipParts = (bytes) => {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let end = bytes.length - 22;
  const lowest = Math.max(0, end - 65535);
  while (end >= lowest && view.getUint32(end, true) !== 0x06054b50) end -= 1;
  if (end < lowest || end < 0) return [];
  const parts = [];
  const count = Math.min(MAX_PARTS, view.getUint16(end + 10, true));
  let at = view.getUint32(end + 16, true);
  while (parts.length < count && at + 46 <= bytes.length && view.getUint32(at, true) === 0x02014b50) {
    const nameLength = view.getUint16(at + 28, true);
    parts.push({
      name: new TextDecoder().decode(bytes.subarray(at + 46, at + 46 + nameLength)),
      packed: view.getUint16(at + 10, true) !== 0,
      size: view.getUint32(at + 20, true),
      at: view.getUint32(at + 42, true),
    });
    at += 46 + nameLength + view.getUint16(at + 30, true) + view.getUint16(at + 32, true);
  }
  return parts;
};

/** The start of one file of an archive as text, at most `limit` bytes of it. */
const readPart = async (bytes, { packed, size, at }, limit) => {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const start = at + 30 + view.getUint16(at + 26, true) + view.getUint16(at + 28, true);
  const data = bytes.subarray(start, start + size);
  if (!packed) return new TextDecoder().decode(data.subarray(0, limit));
  const reader = new Blob([data]).stream().pipeThrough(new DecompressionStream('deflate-raw')).getReader();
  const decoder = new TextDecoder();
  let text = '';
  for (let read = 0; read < limit;) {
    const { done, value } = await reader.read();
    if (done) return text;
    read += value.length;
    text += decoder.decode(value, { stream: true });
  }
  reader.cancel().catch(() => {});
  return text;
};

/** The fonts named in the parts of a file, `[{ name, text }]`, by the names the app knows them by. */
const fontsNamed = (kind, parts) => {
  const families = new Set();
  const ofTheme = new Set();
  let usesTheme = false;
  let bold = false;
  let italic = false;
  for (const { name, text } of parts) {
    const isTheme = /\/theme\//.test(name);
    // A theme lists a font for every script of the world.
    const own = isTheme ? text.replace(/<a:font\b[^>]*>/g, '') : text;
    for (const [, font] of own.matchAll(FONT_NAME))
      (isTheme ? ofTheme : families).add(LOADED_FONTS[font.toLowerCase()]);
    if (isTheme) continue;
    usesTheme ||= /["']\+m[nj]-lt["']|Theme=["'](major|minor)/.test(text);
    bold ||= /<(\w+:)?b(\s*\/?>|\s+\w)|\sb=["'](1|true|on)["']/.test(text);
    italic ||= /<(\w+:)?i(\s*\/?>|\s+\w)|\si=["'](1|true|on)["']/.test(text);
  }
  if (usesTheme) for (const font of ofTheme) families.add(font);
  // A workbook can leave its default font unnamed while naming fonts for other cells.
  if (!families.size || kind === 'xlsx') families.add(USUAL_FONT[kind]);
  const styles = ['Regular', bold && 'Bold', italic && 'Italic', bold && italic && 'BoldItalic'].filter(Boolean);
  return [...families].flatMap((family) => styles.map((style) => `font/${family}-${style}`));
};

/** The names of the fonts an Office file needs. A file that can't be read gets the usual ones: the viewer says why. */
const fontsOf = async (kind, bytes) => {
  const until = performance.now() + MAX_SEARCH_MS;
  const parts = [];
  try {
    let left = MAX_UNPACKED;
    for (const part of zipParts(bytes)) {
      if (!PARTS_WITH_FONTS.test(part.name)) continue;
      if (left <= 0 || performance.now() > until) break;
      const text = await readPart(bytes, part, Math.min(left, MAX_PART));
      left -= text.length;
      parts.push({ name: part.name, text });
    }
  } catch {
    // damaged: the viewer finds out too
  }
  return fontsNamed(kind, parts);
};

/** A font the app sent, as office-engine takes it. */
const officeFont = (name, src) => {
  const [, family, style] = /^font\/(\w+)-(\w+)$/.exec(name);
  return {
    family: family.replace(/^Liberation/, 'Liberation '),
    weight: style.startsWith('Bold') ? 700 : 400,
    style: style.endsWith('Italic') ? 'italic' : 'normal',
    src,
  };
};
