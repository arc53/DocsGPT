import { checkFile } from './fileKind';
import { buffer, container, officeParts, zip } from './testFiles';

const MB = 1024 * 1024;
const damaged = { kind: null, reason: 'damaged' };
const large = { kind: null, reason: 'large' };

describe('which kind of file it is', () => {
  it.each(['docx', 'xlsx', 'pptx'] as const)(
    'knows a %s by its main part',
    async (kind) => {
      expect(await checkFile(zip(officeParts(kind)))).toEqual({ kind });
    },
  );

  it('takes parts that are stored, not packed', async () => {
    const file = zip(officeParts('docx'), { stored: true });
    expect(await checkFile(file)).toEqual({ kind: 'docx' });
  });

  it.each([
    ['Report%201.xml', 'Report%201.xml'],
    ['R%C3%A9seau.xml', 'R%C3%A9seau.xml'],
    ['Report 1.xml', 'Report 1.xml'],
    ['Réseau.xml', 'R%C3%A9seau.xml'],
  ])('matches the main part %s to the override %s', async (name, override) => {
    const parts = officeParts('docx');
    const main = 'word/document.xml';
    const path = `word/${name}`;
    const types = parts['[Content_Types].xml'] as string;
    const relations = parts['_rels/.rels'] as string;
    parts['[Content_Types].xml'] = types.replace(main, `word/${override}`);
    parts['_rels/.rels'] = relations.replace(main, path);
    parts[path] = parts[main];
    delete parts[main];
    expect(await checkFile(zip(parts))).toEqual({ kind: 'docx' });
  });

  // Python's ElementTree writes its own prefixes, and other programs their own
  // way to say where the main part is.
  it('reads the lists however a program wrote them', async () => {
    const file = zip({
      '[content_types].xml': `<n:Types xmlns:n="http://schemas.openxmlformats.org/package/2006/content-types"><n:Override ContentType='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml' PartName='/XL/Workbook.xml'/></n:Types>`,
      '_rels/.rels': `<n:Relationships xmlns:n="http://schemas.openxmlformats.org/package/2006/relationships"><n:Relationship Target="/xl/workbook.xml" Type="http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument"/></n:Relationships>`,
      'xl/workbook.xml': '<x/>',
    });
    expect(await checkFile(file)).toEqual({ kind: 'xlsx' });
  });

  it('takes the type of the main part from its extension too', async () => {
    const file = zip(
      officeParts('pptx', {
        '[Content_Types].xml': `<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/></Types>`,
      }),
    );
    expect(await checkFile(file)).toEqual({ kind: 'pptx' });
  });

  it.each([
    ['docx', 'wordprocessingml.document', 'wordprocessingml.template'],
    ['xlsx', 'spreadsheetml.sheet', 'spreadsheetml.template'],
    ['pptx', 'presentationml.presentation', 'presentationml.slideshow'],
  ] as const)('takes a template or a slide show for a %s', async (...row) => {
    const [kind, usual, other] = row;
    const parts = officeParts(kind);
    const types = parts['[Content_Types].xml'] as string;
    parts['[Content_Types].xml'] = types.replace(usual, other);
    expect(await checkFile(zip(parts))).toEqual({ kind });
  });

  it('knows a PDF by its header, which may come a little later', async () => {
    expect(await checkFile(buffer('%PDF-1.7\n'))).toEqual({ kind: 'pdf' });
    const late = buffer(`${'\n'.repeat(1000)}%PDF-1.4`);
    expect(await checkFile(late)).toEqual({ kind: 'pdf' });
    const never = buffer(`${'\n'.repeat(2000)}%PDF-1.4`);
    expect(await checkFile(never)).toEqual(damaged);
  });

  it('takes a Word file that holds a PDF for a Word file', async () => {
    const parts = { 'a.pdf': '%PDF-1.7', ...officeParts('docx') };
    expect(await checkFile(zip(parts, { stored: true }))).toEqual({
      kind: 'docx',
    });
  });

  it('says when a file is locked with a password', async () => {
    const file = container(['EncryptionInfo', 'EncryptedPackage']);
    expect(await checkFile(file)).toEqual({ kind: null, reason: 'password' });
  });

  it('gives no reason for a file of the old Office', async () => {
    expect(await checkFile(container(['WordDocument']))).toEqual({
      kind: null,
      reason: null,
    });
  });

  const whole = new Uint8Array(zip(officeParts('docx')));
  it.each([
    ['empty', new ArrayBuffer(0)],
    ['only text', buffer('Name,Total\nA,1')],
    ['cut off', whole.slice(0, -40).buffer],
    ['a zip of something else', zip({ 'notes.txt': 'hello' })],
    [
      'without its main part',
      zip(Object.fromEntries(Object.entries(officeParts('docx')).slice(0, 2))),
    ],
    ['a file with macros', zip(macros())],
    ['a list that defines its own words', zip(entities())],
    ['a list in two bytes for a letter', zip(wideList())],
  ])('calls a file damaged that is %s', async (_what, file) => {
    expect(await checkFile(file)).toEqual(damaged);
  });

  it('calls a file damaged whose parts do not unpack', async () => {
    const parts = { 'a.bin': 'a'.repeat(500), ...officeParts('docx') };
    const bytes = new Uint8Array(zip(parts));
    // The first part comes right after its name.
    bytes.fill(0xff, 30 + 'a.bin'.length, 30 + 'a.bin'.length + 4);
    expect(await checkFile(bytes.buffer)).toEqual(damaged);
  });
});

describe('how large a file may be', () => {
  it('stops at 25 MB', async () => {
    const file = new Uint8Array(25 * MB + 1);
    file.set(new Uint8Array(buffer('%PDF-1.7')));
    expect(await checkFile(file.buffer)).toEqual(large);
    expect(await checkFile(file.slice(0, 25 * MB).buffer)).toEqual({
      kind: 'pdf',
    });
  });

  it('counts what really comes out, not what the zip says', async () => {
    const file = zip(
      officeParts('xlsx', {
        'xl/a.xml': new Uint8Array(60 * MB),
        'xl/b.xml': new Uint8Array(60 * MB),
      }),
      { lies: 1000 },
    );
    expect(file.byteLength).toBeLessThan(MB);
    expect(await checkFile(file)).toEqual(large);
  });

  it('takes a file that unpacks to less, whatever the zip says', async () => {
    const file = zip(
      officeParts('xlsx', { 'xl/a.xml': new Uint8Array(20 * MB) }),
      { lies: 500 * MB },
    );
    expect(await checkFile(file)).toEqual({ kind: 'xlsx' });
  });

  it('takes no zip with a great many parts', async () => {
    const many = Object.fromEntries(
      Array.from({ length: 10_001 }, (_, index) => [`p${index}`, '']),
    );
    const file = zip(officeParts('docx', many), { stored: true });
    expect(await checkFile(file)).toEqual(large);
  });

  it('takes no zip whose parts share their bytes', async () => {
    const parts = { 'a.bin': 'a'.repeat(5000), ...officeParts('docx') };
    const file = zip({ ...parts, 'b.bin': '' }, { stored: true });
    const view = new DataView(file);
    // The last entry, `b.bin`, claims the bytes of the first.
    const last = file.byteLength - 22 - 46 - 'b.bin'.length;
    view.setUint32(last + 20, 5000, true);
    view.setUint32(last + 42, 0, true);
    expect(await checkFile(file)).toEqual(damaged);
  });

  // Unpacking takes a moment. The page has to stay alive meanwhile.
  it('lets the page breathe while it counts', async () => {
    let breaths = 0;
    const timer = setInterval(() => (breaths += 1), 1);
    await checkFile(
      zip(officeParts('xlsx', { 'xl/a.xml': new Uint8Array(90 * MB) })),
    );
    clearInterval(timer);
    expect(breaths).toBeGreaterThan(1);
  });

  // A real one has 50 KB at most, and a browser may need a minute for 4 MB.
  it('takes no zip with a very long list', async () => {
    const parts = officeParts('docx');
    const types = parts['[Content_Types].xml'] as string;
    const withRoom = (length: number) =>
      zip({ ...parts, '[Content_Types].xml': types + ' '.repeat(length) });
    expect(await checkFile(withRoom(MB / 2))).toEqual({ kind: 'docx' });
    expect(await checkFile(withRoom(MB))).toEqual(large);
  });

  it('stops counting when the reader has moved on', async () => {
    const file = zip(
      officeParts('xlsx', { 'xl/a.xml': new Uint8Array(90 * MB) }),
    );
    const left = new AbortController();
    const check = checkFile(file, left.signal);
    left.abort();
    await expect(check).rejects.toThrow();
  });
});

function macros() {
  const parts = officeParts('docx');
  const list = parts['[Content_Types].xml'] as string;
  return {
    ...parts,
    '[Content_Types].xml': list.replace(
      'openxmlformats-officedocument.wordprocessingml.document',
      'ms-word.document.macroEnabled',
    ),
  };
}

/** UTF-16 is allowed there too, but none of the files we tried has it. */
function wideList() {
  const parts = officeParts('docx');
  const list = `\uFEFF${parts['_rels/.rels'] as string}`;
  const units = Uint16Array.from(list, (letter) => letter.charCodeAt(0));
  return { ...parts, '_rels/.rels': new Uint8Array(units.buffer) };
}

function entities() {
  const parts = officeParts('docx');
  const list = parts['_rels/.rels'] as string;
  return {
    ...parts,
    '_rels/.rels': list.replace(
      '?>',
      '?><!DOCTYPE x [<!ENTITY a "aaaaaaaaaa">]>',
    ),
  };
}
