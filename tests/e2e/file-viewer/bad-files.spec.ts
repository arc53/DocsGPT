// A file that can't be shown says so, and in time. One that wants to run
// something is shown, and runs nothing.

import { expect, test } from './app';
import { docx, PASSWORD_PDF, PASSWORD_XLSX, pdf, pptx, xlsx } from './files';

const HTML = Buffer.from('<!doctype html><script>alert(1)</script><p>Hello');
const WORD = docx('Hello');
const PDF = pdf([{ text: ['Hello'] }]);

const damaged = {
  'an empty Word file': ['docx', Buffer.alloc(0)],
  'an empty PDF file': ['pdf', Buffer.alloc(0)],
  'a web page named .docx': ['docx', HTML],
  'a web page named .pdf': ['pdf', HTML],
  'a Word file cut in half': ['docx', WORD.subarray(0, WORD.length / 2)],
  'an Excel file without its sheets': [
    'xlsx',
    xlsx({ Costs: [[1]] }).subarray(0, 300),
  ],
} as const;

for (const [name, [kind, file]] of Object.entries(damaged))
  test(name, async ({ app }) => {
    expect(await app.show(kind, file)).toBe('damaged');
    await expect(app.page.locator('iframe')).toHaveCount(0);
  });

test('a file with a password', async ({ app }) => {
  expect(await app.show('xlsx', PASSWORD_XLSX)).toBe('password');
  expect(await app.show('pdf', PASSWORD_PDF)).toBe('password');
});

test('a Word file whose text the viewer gives up on is no empty page', async ({
  app,
}) => {
  const more = `${'<w:tbl><w:tr><w:tc>'.repeat(1500)}<w:p/>${'</w:tc></w:tr></w:tbl><w:p/>'.repeat(1500)}`;
  expect(await app.show('docx', docx('Hello', { more }))).toBe('damaged');
});

test('an empty Word file is no damaged one', async ({ app }) => {
  expect(await app.show('docx', docx(''))).toBe('drawn');
});

test('a small file that unpacks to a huge one gets an answer', async ({
  app,
}) => {
  const bomb = docx('Hello', { more: ' '.repeat(300_000_000) });
  expect(bomb.length).toBeLessThan(400_000);
  const from = Date.now();
  expect(['drawn', 'damaged', 'slow']).toContain(await app.show('docx', bomb));
  expect(Date.now() - from).toBeLessThan(25_000);
  // And the app is still there.
  expect(await app.show('pdf', PDF)).toBe('drawn');
});

test('HTML in a file is text', async ({ app }) => {
  const html =
    '"><img src=x onerror="top.postMessage(\'RAN\', \'*\')"><script>top.postMessage("RAN", "*")</script>';
  await app.page.evaluate(() =>
    addEventListener('message', ({ data }) => {
      if (data === 'RAN') window.said.push({ type: 'ran' });
    }),
  );
  const ran = `/OpenAction<</S/JavaScript/JS(app.alert\\(1\\); top.postMessage\\('RAN', '*'\\))>>`;
  const files = {
    docx: docx(html, { font: html.replaceAll(/["<>&]/g, '') }),
    xlsx: xlsx({ '<img src=x>': [[html, '=HYPERLINK("javascript:1","x")']] }),
    pptx: pptx([html]),
    pdf: pdf([{ text: [html] }], ran),
  } as const;
  for (const [kind, file] of Object.entries(files)) {
    expect(await app.show(kind as keyof typeof files, file)).toBe('drawn');
    await app.page.waitForTimeout(300);
    expect(await app.said()).toEqual([{ type: 'drawn' }]);
    const text = await app.frame.evaluate(() => document.body.innerText);
    expect(text).toContain('<img src=x onerror=');
  }
});
