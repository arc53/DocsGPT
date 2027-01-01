// The app reads two lists in a Word, Excel or PowerPoint file by itself. A long
// one must not stop the app.

import { expect, test } from './app';
import { zip } from './files';

const FORMAT = 'application/vnd.openxmlformats-officedocument';
const RELATIONS = `<Relationships><Relationship Type="x/officeDocument" Target="word/document.xml"/></Relationships>`;
const list = (more: string) =>
  `<Types><Override PartName="/word/document.xml" ContentType="${FORMAT}.wordprocessingml.document.main+xml"/>${more}</Types>`;

const LENGTH = 900_000; // just within what the app reads at all
const times = (count: number, make: (index: number) => string) =>
  Array.from({ length: count }, (_, index) => make(index)).join('');
const name = (index: number) => index.toString(36).padStart(4, '0');

const lists = {
  'many tags': times(LENGTH / 4, () => '<a/>'),
  'tags in tags':
    times(LENGTH / 7, () => '<a>') + times(LENGTH / 7, () => '</a>'),
  'many attributes': `<a ${times(LENGTH / 9, (index) => `b${name(index)}="" `)}/>`,
  'many namespaces': `<a ${times(LENGTH / 20, (index) => `xmlns:b${name(index)}="u${name(index)}" `)}/>`,
  'namespaces in namespaces':
    times(4000, (index) => `<a xmlns:b${name(index)}="u${index}">`) +
    times(40_000, () => '<c:a xmlns:c="d"/>') +
    times(4000, () => '</a>'),
};

for (const [what, more] of Object.entries(lists))
  test(`a list with ${what} does not stop the app`, async ({ app }) => {
    const file = zip({
      '[Content_Types].xml': list(more),
      '_rels/.rels': RELATIONS,
      'word/document.xml': '<x/>',
    });
    const { check, longest } = await app.page.evaluate(async (packed) => {
      const { checkFile } = await import(
        '/src/filePreview/fileKind.ts' as string
      );
      const bytes = Uint8Array.from(atob(packed), (one) => one.charCodeAt(0));
      let last = performance.now();
      let longest = 0;
      const look = () => {
        longest = Math.max(longest, performance.now() - last);
        last = performance.now();
      };
      const timer = setInterval(look, 5);
      const check = await checkFile(bytes.buffer);
      look();
      clearInterval(timer);
      return { check, longest };
    }, file.toString('base64'));
    expect(check).toEqual({ kind: 'docx' });
    // It takes some milliseconds. A slow machine is no reason to fail.
    expect(longest).toBeLessThan(1000);
  });
