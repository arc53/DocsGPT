// The keyboard, links and the app's own keys: what the reader does in a file.

import { type App, expect, test } from './app';
import { docx, pdf, pptx, xlsx } from './files';

const LINKS = [
  'https://example.com/a?b=c',
  'mailto:me@example.com',
  'javascript:top.location="https://example.com/"',
  'file:///etc/passwd',
  'data:text/html,x',
];

const links = async (app: App) =>
  (await app.said()).filter(({ type }) => type === 'link');

const kinds = {
  docx: docx('Hello'),
  xlsx: xlsx({ Costs: [['Rent', 1200]] }),
  pptx: pptx(['Hello']),
  pdf: pdf([{ text: ['Hello'] }]),
} as const;

for (const [kind, file] of Object.entries(kinds))
  test(`${kind}: someone who types in the chat goes on typing`, async ({
    app,
  }) => {
    const message = app.page.locator('#message');
    await message.focus();
    await app.start(kind as keyof typeof kinds, file);
    for (let letter = 0; letter < 20; letter += 1) {
      await app.page.keyboard.type('x');
      await app.page.waitForTimeout(50);
    }
    expect(await app.answer()).toBe('drawn');
    await app.page.waitForTimeout(500);
    await app.page.keyboard.type('y');
    expect(await message.inputValue()).toBe(`${'x'.repeat(20)}y`);

    // A press in the file brings the keyboard there. Nobody types and presses
    // in the same second.
    await app.page.waitForTimeout(1000);
    await app.pointAt('#file');
    await app.page.mouse.click(500, 300);
    await app.page.keyboard.type('z');
    expect(await message.inputValue()).toBe(`${'x'.repeat(20)}y`);
    await expect.poll(() => app.said()).toContainEqual({ type: 'pressed' });
  });

test('links in a Word file', async ({ app }) => {
  const pages = [{ text: ['One'] }, { text: ['Two'] }, { text: ['Three'] }];
  await app.show('docx', docx(pages, { links: [...LINKS, '#3'] }));
  const link = (text: string) => `file-link:has-text(${JSON.stringify(text)})`;
  for (const address of LINKS)
    if (await app.frame.locator(link(address)).count()) {
      await app.pointAt(link(address));
      await app.page.mouse.down();
      await app.page.mouse.up();
    }
  await expect
    .poll(() => links(app))
    .toEqual([
      { type: 'link', url: 'https://example.com/a?b=c' },
      { type: 'link', url: 'mailto:me@example.com' },
    ]);
  await app.pointAt(link('#3'));
  await app.page.mouse.down();
  await app.page.mouse.up();
  await expect
    .poll(async () => (await app.state())?.place)
    .toEqual({ at: 3, count: 3 });
  expect(await links(app)).toHaveLength(2);
  expect(app.page.context().pages()).toHaveLength(1);
});

test('links in a PDF', async ({ app }) => {
  const actions = ['/S/JavaScript/JS(app.alert\\(1\\))', '/S/Named/N/LastPage'];
  const file = pdf([{ links: [...LINKS, 3, ...actions] }, {}, {}, {}]);
  await app.show('pdf', file);
  await app.pointAt('.page');
  // The middle of each, 200 pt from the top and 40 pt apart.
  const { x, y, width } = (await app.frame
    .locator('.page')
    .first()
    .boundingBox())!;
  const pressAt = (index: number) =>
    app.page.mouse.click(
      x + (100 * width) / 595,
      y + ((200 + index * 40 - 12) * width) / 595,
    );
  for (let index = 0; index < LINKS.length; index += 1) await pressAt(index);
  await pressAt(6); // the script
  await expect
    .poll(() => links(app))
    .toEqual([
      { type: 'link', url: 'https://example.com/a?b=c' },
      { type: 'link', url: 'mailto:me@example.com' },
    ]);
  expect((await app.state())?.place?.at).toBe(1);
  await pressAt(5);
  await expect.poll(async () => (await app.state())?.place?.at).toBe(3);
  expect(await links(app)).toHaveLength(2);
  expect(app.page.context().pages()).toHaveLength(1);
});

test('links by the keyboard', async ({ app }) => {
  await app.show('pdf', pdf([{ links: [LINKS[0], 2] }, {}]));
  await app.pointAt('.page');
  await app.page.mouse.click(500, 500);
  await app.frame.locator('file-link').first().focus();
  await app.page.keyboard.press('Enter');
  await expect
    .poll(() => links(app))
    .toEqual([{ type: 'link', url: LINKS[0] }]);
  await app.frame.locator('.links > *').nth(1).focus();
  await app.page.keyboard.press('Enter');
  await expect.poll(async () => (await app.state())?.place?.at).toBe(2);
});

test("the app's own keys", async ({ app }) => {
  await app.show('xlsx', kinds.xlsx);
  await app.pointAt('#file');
  await app.page.mouse.click(500, 300);
  await app.page.keyboard.press('ControlOrMeta+k');
  await app.page.keyboard.press('Escape');
  await expect
    .poll(async () => (await app.said()).filter(({ type }) => type === 'key'))
    .toEqual([
      { type: 'key', key: 'Search' },
      { type: 'key', key: 'Escape' },
    ]);
});
