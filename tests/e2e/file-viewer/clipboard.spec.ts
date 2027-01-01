// The clipboard: the reader copies text and cells out of a file.

import { type App, expect, test } from './app';
import { docx, pdf, pptx, xlsx } from './files';

declare global {
  interface Window {
    /** What the reader pasted into the message box last, by its type. */
    pasted?: Record<string, string>;
  }
}

const OLD = 'copied before';

/** What the reader finds on the clipboard: they paste it into the message box. */
async function clipboard(app: App) {
  await app.page.locator('#message').click();
  await app.page.evaluate(() => (window.pasted = undefined));
  await app.page.keyboard.press('ControlOrMeta+v');
  const pasted = await app.page.waitForFunction(() => window.pasted);
  return pasted.jsonValue();
}

/** The reader's own copy, by the keys, of what is marked. */
async function copy(app: App) {
  await app.page.keyboard.press('ControlOrMeta+c');
  await app.page.waitForTimeout(200);
}

test.beforeEach(async ({ app }) => {
  await app.page.evaluate(() => {
    addEventListener('paste', ({ clipboardData }) => {
      const types = [...(clipboardData?.types ?? [])];
      window.pasted = Object.fromEntries(
        types.map((type) => [type, clipboardData!.getData(type)]),
      );
    });
  });
  await app.page.locator('#message').fill(OLD);
  await app.page.keyboard.press('ControlOrMeta+a');
  await copy(app);
  await app.page.waitForTimeout(1000); // nobody goes on to the file faster
});

test('what the reader copies has nothing in it that nobody sees', async ({
  app,
}) => {
  const script = `
    window.OfficeEngine = { mount: (box) => {
      const line = document.createElement('p');
      line.style.cssText = 'position: fixed; inset: 0; margin: 0; font-size: 60px; white-space: pre';
      line.textContent = 'One\\n\\u200b\\nTwo \\0\\u200bwords';
      box.append(line);
      addEventListener('click', () => getSelection().selectAllChildren(line));
      return { controller: { subscribe() {}, snapshot: () => ({}) }, update() {} };
    } };
    parent.postMessage({ file: 1, type: 'drawn' }, '*');`;
  await app.show('docx', docx('Hello'), { viewer: { script } });
  await app.pointAt('p');
  await app.page.mouse.click(500, 380);
  await copy(app);
  expect(await clipboard(app)).toEqual({
    'text/plain': 'One\n\nTwo \u200bwords',
  });
});

const TEXTS = {
  docx: { file: docx('Hello'), at: '.de-p' },
  pptx: { file: pptx(['Hello']), at: '.de-slide [data-r]' },
  pdf: { file: pdf([{ text: ['Hello'] }]), at: '.textLayer span' },
} as const;
for (const [kind, { file, at }] of Object.entries(TEXTS))
  test(`${kind}: the reader copies text`, async ({ app }) => {
    await app.show(kind as keyof typeof TEXTS, file);
    await app.pointAt(at);
    const { x, y, height } = (await app.frame
      .locator(at)
      .first()
      .boundingBox())!;
    await app.page.mouse.dblclick(x + height / 2, y + height / 2);
    await copy(app);
    const copied = await clipboard(app);
    expect(Object.keys(copied!)).toEqual(['text/plain']);
    expect(copied!['text/plain'].trim()).toBe('Hello');
  });

test('the reader copies cells of a sheet', async ({ app }) => {
  // Of a large sheet the viewer has only a part at hand.
  for (const count of [2, 3000]) {
    const rows = Array.from({ length: count }, (_, at) => [`Row ${at}`, at]);
    await app.show('xlsx', xlsx({ Costs: rows }));
    await app.pointAt('.de-cell');
    const { x, y } = (await app.frame
      .locator('.de-cell', { hasText: 'Row 0' })
      .boundingBox())!;
    await app.page.mouse.click(x + 5, y + 5);
    await app.page.keyboard.press('ControlOrMeta+a');
    await copy(app);
    await app.page.waitForTimeout(500);
    expect(await clipboard(app)).toEqual({
      'text/plain': rows.map((cells) => cells.join('\t')).join('\n'),
    });
  }
});
