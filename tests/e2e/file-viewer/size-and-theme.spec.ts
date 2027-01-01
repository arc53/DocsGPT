// How large a file is shown, and in which colours.

import { type App, expect, test } from './app';
import { docx, pdf, xlsx } from './files';

const LINE = 'The tenant pays the rent on the first day of every month. ';
const PARAGRAPH = LINE.repeat(6).trim();
/** A line of a PDF that reaches from the left to the right margin. */
const PDF_LINE =
  'The tenant pays the rent on the first day of every month, by bank transfer or in cash.';

const zoom = async (app: App) => (await app.state())?.zoom;
const zoomTo = (app: App, to: string) =>
  app.page.evaluate((next) => window.host?.zoom(next), to);
const setWidth = (app: App, width: number) =>
  app.page.evaluate((px) => {
    document.getElementById('box')!.style.width = `${px}px`;
  }, width);

/** The text on the first page, from its left to its right edge in the frame. */
const textEdges = (app: App, selector: string) =>
  app.frame.evaluate((where) => {
    const range = document.createRange();
    range.selectNodeContents(document.querySelector(where)!);
    const all = [...range.getClientRects()].filter(({ width }) => width > 0);
    return {
      left: Math.min(...all.map(({ left }) => left)),
      right: Math.max(...all.map(({ right }) => right)),
    };
  }, selector);

const files = {
  docx: {
    file: docx([{ text: [PARAGRAPH] }, { text: [PARAGRAPH] }]),
    text: '.de-page-body',
  },
  pdf: {
    file: pdf([{ text: Array(5).fill(PDF_LINE) }, { text: [PDF_LINE] }]),
    text: '.textLayer',
  },
} as const;

for (const [name, { file, text }] of Object.entries(files)) {
  const kind = name as keyof typeof files;

  test(`${kind}: the whole page, or its text over the whole width`, async ({
    app,
  }) => {
    await app.show(kind, file);
    const whole = (await zoom(app))!;
    expect(whole).toMatchObject({ fit: 'page', canFitText: true });

    await zoomTo(app, 'text');
    await expect.poll(async () => (await zoom(app))?.fit).toBe('text');
    expect((await zoom(app))!.percent).toBeGreaterThan(whole.percent * 1.1);
    await expect(async () => {
      const { left, right } = await textEdges(app, text);
      expect(left).toBeGreaterThanOrEqual(8);
      expect(left).toBeLessThan(40);
      expect(right).toBeLessThanOrEqual(592);
    }).toPass();

    await zoomTo(app, 'page');
    await expect.poll(() => zoom(app)).toEqual(whole);
  });

  test(`${kind}: opens with the text fitted`, async ({ app }) => {
    await app.show(kind, file, { fit: 'text' });
    expect(await zoom(app)).toMatchObject({ fit: 'text', canFitText: true });
  });

  test(`${kind}: zoom in steps, and the fit is off`, async ({ app }) => {
    await app.show(kind, file);
    const { percent } = (await zoom(app))!;
    await zoomTo(app, 'in');
    await expect.poll(async () => (await zoom(app))?.fit).toBe(null);
    const larger = (await zoom(app))!.percent;
    expect(Math.abs(larger - percent * 1.25)).toBeLessThanOrEqual(2.5);
    for (let step = 0; step < 9; step += 1) await zoomTo(app, 'in');
    // office-engine goes no further than 300%.
    await expect
      .poll(async () => (await zoom(app))?.percent)
      .toBe(kind === 'pdf' ? 400 : 300);
    for (let step = 0; step < 15; step += 1) await zoomTo(app, 'out');
    await expect.poll(async () => (await zoom(app))?.percent).toBe(25);
  });

  test(`${kind}: a narrow panel`, async ({ app }) => {
    await app.show(kind, file);
    const { percent } = (await zoom(app))!;
    for (let width = 600; width >= 360; width -= 20) {
      await setWidth(app, width);
      await app.page.waitForTimeout(16);
    }
    await expect
      .poll(async () => (await zoom(app))!.percent)
      .toBeLessThan(percent * 0.65);
    await expect(async () => {
      const page = app.frame.locator('.page, .de-page').first();
      const { x, width } = (await page.boundingBox())!;
      expect(x).toBeGreaterThanOrEqual(200);
      expect(x + width).toBeLessThanOrEqual(560);
      expect(width).toBeGreaterThan(300);
    }).toPass();
  });
}

test('a wide table is shown whole while the text is fitted', async ({
  app,
}) => {
  const table = 14000; // 933 px on a page of 794 px
  const file = docx([
    { text: [PARAGRAPH] },
    { text: [PARAGRAPH] },
    { text: [PARAGRAPH] },
    { text: [PARAGRAPH] },
    { text: [PARAGRAPH], sideways: true, table },
  ]);
  await app.show('docx', file, { fit: 'text' });
  await expect.poll(async () => (await zoom(app))?.fit).toBe('text');
  await app.frame.evaluate(() => {
    const area = document.querySelector('.de-scroll')!;
    area.scrollTop = area.scrollHeight;
  });
  await expect(async () => {
    const page = await app.frame.locator('.de-page').last().boundingBox();
    expect(page!.x).toBeGreaterThanOrEqual(200);
    expect(page!.x + page!.width).toBeLessThanOrEqual(800);
  }).toPass();
});

test('a file that starts with a sideways page has no text to fit', async ({
  app,
}) => {
  const sideways = [{ text: [PARAGRAPH], sideways: true }];
  await app.show('docx', docx(sideways), { fit: 'text' });
  expect(await zoom(app)).toMatchObject({ fit: 'page', canFitText: false });
  const wide = [{ text: [PDF_LINE], width: 842, height: 595 }];
  await app.show('pdf', pdf(wide), { fit: 'text' });
  expect(await zoom(app)).toMatchObject({ fit: 'page', canFitText: false });
});

test('one sideways page does not make the others small', async ({ app }) => {
  const upright = { text: [PARAGRAPH] };
  await app.show('docx', docx([upright]));
  const alone = await zoom(app);
  await app.show('docx', docx([upright, { ...upright, sideways: true }]));
  expect(await zoom(app)).toEqual(alone);
});

test('a sheet keeps its size when the panel changes', async ({ app }) => {
  await app.show('xlsx', xlsx({ Costs: [['Rent', 1200]] }));
  await setWidth(app, 400);
  await app.page.waitForTimeout(300);
  expect((await zoom(app))?.percent).toBe(100);
});

const LONG = pdf(
  Array.from({ length: 500 }, (_, index) => ({ text: [`Page ${index + 1}`] })),
);
const scrollTo = (app: App, page: number) =>
  app.frame.evaluate(async (number) => {
    const box = document.getElementById('file')!;
    box.scrollTop = ((number - 1) / 500) * box.scrollHeight;
  }, page);
const placeAt = async (app: App) => (await app.state())?.place?.at;

test('a long PDF holds only the pages near the view', async ({ app }) => {
  expect(await app.show('pdf', LONG)).toBe('drawn');
  for (const page of [100, 200, 300, 400, 499]) {
    await scrollTo(app, page);
    await expect
      .poll(() => app.frame.evaluate(() => document.body.innerText))
      .toContain(`Page ${page}`);
    expect(await app.frame.locator('.page').count()).toBeLessThan(12);
  }
  expect(await placeAt(app)).toBeGreaterThanOrEqual(499);
});

test('the place in a file stays when the panel changes', async ({ app }) => {
  await app.show('pdf', LONG);
  await scrollTo(app, 250);
  await expect.poll(() => placeAt(app)).toBeGreaterThan(248);
  const before = await placeAt(app);
  for (let width = 600; width >= 300; width -= 10) await setWidth(app, width);
  await expect.poll(async () => (await zoom(app))?.percent).toBeLessThan(40);
  expect(Math.abs((await placeAt(app))! - before!)).toBeLessThanOrEqual(1);

  const pages = Array.from({ length: 12 }, (_, at) => ({
    text: [`P${at + 1}`],
  }));
  await setWidth(app, 600);
  await app.show('docx', docx(pages));
  await app.frame.evaluate(() => {
    const area = document.querySelector('.de-scroll')!;
    area.scrollTop = area.scrollHeight / 2;
  });
  await expect.poll(() => placeAt(app)).toBeGreaterThan(5);
  const word = await placeAt(app);
  await setWidth(app, 340);
  await expect.poll(async () => (await zoom(app))?.percent).toBeLessThan(45);
  expect(Math.abs((await placeAt(app))! - word!)).toBeLessThanOrEqual(1);
});

test('a page as large as a wall gets no larger a picture than others', async ({
  app,
}) => {
  await app.show('pdf', pdf([{ text: ['x'], width: 14400, height: 14400 }]));
  const original = await app.frame.evaluateHandle(() =>
    document.querySelector('.pages canvas')!,
  );
  for (let step = 0; step < 20; step += 1) await zoomTo(app, 'in');
  await expect.poll(async () => (await zoom(app))?.percent).toBe(400);
  // The old canvas stays stretched until the new one has finished painting.
  await expect
    .poll(() => original.evaluate((canvas) => canvas.isConnected))
    .toBe(false);
  const pixels = await app.frame
    .locator('.pages canvas')
    .evaluate((canvas: HTMLCanvasElement) => canvas.width * canvas.height);
  expect(pixels).toBeGreaterThan(0);
  expect(pixels).toBeLessThanOrEqual(16_000_000);
});

for (const kind of ['docx', 'pdf'] as const)
  test(`${kind}: light and dark, without opening the file again`, async ({
    app,
  }) => {
    await app.show(kind, files[kind].file);
    const background = () =>
      app.frame.evaluate(() => getComputedStyle(document.body).backgroundColor);
    const light = await background();
    await app.page.evaluate(() =>
      window.host?.setTheme(window.fileTheme('dark')),
    );
    await expect.poll(background).not.toBe(light);
    expect(await app.said()).toEqual([{ type: 'drawn' }]);
    await app.show(kind, files[kind].file, { dark: true });
    expect(await background()).not.toBe(light);
  });
