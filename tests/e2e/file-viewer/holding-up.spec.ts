// A viewer that hangs or breaks must not take the app with it, and nothing of a
// file may stay behind once it is closed.

import { expect, test } from './app';
import { docx, pdf, xlsx } from './files';

const WORD = docx('Hello');
const PDF = pdf([{ text: ['Hello'] }]);

/** A viewer that says it has drawn the file, and then does `code`. */
const viewer = (code: string) => ({
  script: `
    window.OfficeEngine = { mount: () => ({ controller: { subscribe() {}, snapshot: () => ({}) }, update() {} }) };
    parent.postMessage({ file: 1, type: 'drawn' }, '*');
    ${code}`,
});

test('a closed file leaves nothing behind', async ({ app }) => {
  for (const [kind, file] of [
    ['docx', WORD],
    ['pdf', PDF],
    ['xlsx', xlsx({ Costs: [[1]] })],
  ] as const) {
    await app.show(kind, file);
    await app.page.evaluate(() => window.host?.destroy());
    await expect(app.page.locator('iframe')).toHaveCount(0);
    await expect.poll(() => app.page.workers().length).toBe(0);
    expect(app.page.frames()).toHaveLength(1);
  }
  // Closed while it opens.
  await app.start('docx', WORD);
  await app.page.evaluate(() => window.host?.destroy());
  await app.page.waitForTimeout(1500);
  expect(await app.said()).toEqual([]);
  await expect(app.page.locator('iframe')).toHaveCount(0);
});

test('one file after another, each in a new frame', async ({ app }) => {
  await app.start('docx', docx('First'));
  await app.start('docx', docx('Second'));
  expect(await app.show('docx', docx('Third'))).toBe('drawn');
  expect(await app.frame.evaluate(() => document.body.innerText)).toContain(
    'Third',
  );
  expect(await app.said()).toEqual([{ type: 'drawn' }]);
  await expect(app.page.locator('iframe')).toHaveCount(1);
});

test('a viewer that breaks', async ({ app }) => {
  const broken = [
    'throw new Error("no")',
    'this is no script',
    'window.OfficeEngine = {}',
    // An error while it draws: it takes everything away again.
    `window.OfficeEngine = { mount: (box) => {
      const page = document.createElement('p');
      box.append(page);
      setTimeout(() => page.remove(), 100);
      return { controller: {} };
    } }`,
  ];
  for (const script of broken)
    expect(await app.show('docx', WORD, { viewer: { script } })).toBe(
      'damaged',
    );
});

test('a viewer that never draws', async ({ app }) => {
  const from = Date.now();
  const script = 'window.OfficeEngine = { mount: () => ({ controller: {} }) }';
  expect(await app.show('docx', WORD, { viewer: { script } })).toBe('slow');
  expect(Date.now() - from).toBeLessThan(25_000);
  expect(await app.show('pdf', PDF)).toBe('drawn');
});

test('a worker that never answers', async ({ app }) => {
  test.slow();
  const script = `window.OfficeEngine = { mount: (box, options) => { options.worker(); return { controller: {} } } }`;
  const endless = { script, worker: 'for (;;);' };
  expect(await app.show('docx', WORD, { viewer: endless })).toBe('slow');
  await expect.poll(() => app.page.workers().length).toBe(0);
  expect(await app.show('pdf', PDF)).toBe('drawn');
});

test('a viewer that hangs', async ({ app, browserName }) => {
  // The others run the frame in the process of the app, and with it the app
  // hangs too. A file can't be cut off there.
  test.skip(browserName !== 'chromium');
  await app.show('docx', WORD, {
    viewer: viewer('setTimeout(() => { for (;;); }, 300)'),
  });
  await expect
    .poll(async () => (await app.said()).at(-1), { timeout: 20_000 })
    .toEqual({ type: 'failed', reason: 'crashed' });
  await expect(app.page.locator('iframe')).toHaveCount(0);
  // Not in the process that still hangs.
  expect(await app.show('pdf', PDF)).toBe('drawn');
});
