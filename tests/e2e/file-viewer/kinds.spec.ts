// Each kind of file is drawn, by the viewers the app ships.

import { type App, expect, test } from './app';
import { docx, pdf, PICTURES, pptx, xlsx } from './files';

const BOOK = xlsx({
  Costs: [
    ['Rent', 1200],
    ['Food', 300],
  ],
  Income: [['Salary', 4100]],
});

/** The words in the frame. */
const words = (app: App) =>
  app.frame.evaluate(() => document.body.innerText.replace(/\s+/g, ' '));

test('a Word file', async ({ app }) => {
  const file = docx([{ text: ['Hello Word'] }, { text: ['Second page'] }]);
  expect(await app.show('docx', file)).toBe('drawn');
  expect(await words(app)).toContain('Hello Word');
  await expect
    .poll(() => app.state())
    .toEqual({
      place: { at: 1, count: 2 },
      sheets: null,
      zoom: { percent: 70, fit: 'page', canFitText: true },
    });
});

test('an Excel file, with the line that shows what is in a cell', async ({
  app,
}) => {
  expect(await app.show('xlsx', BOOK)).toBe('drawn');
  expect(await app.state()).toEqual({
    place: null,
    sheets: [
      { id: expect.any(String), name: 'Costs', current: true },
      { id: expect.any(String), name: 'Income', current: false },
    ],
    zoom: { percent: 100, fit: null, canFitText: false },
  });
  expect(await words(app)).toMatch(/A1 Rent.*1200/);

  const id = (await app.state())?.sheets?.[1].id ?? '';
  await app.page.evaluate((sheet) => window.host?.openSheet(sheet), id);
  await expect.poll(() => words(app)).toContain('Salary');
  await expect
    .poll(async () => (await app.state())?.sheets?.map((one) => one.current))
    .toEqual([false, true]);
});

test('a workbook that starts with a chart instead of cells', async ({
  app,
}) => {
  const file = xlsx({ Chart: null, Costs: [['Rent', 1200]] });
  expect(await app.show('xlsx', file)).toBe('drawn');
  const sheets = (await app.state())?.sheets ?? [];
  expect(sheets.map(({ name }) => name)).toEqual(['Chart', 'Costs']);

  await app.page.evaluate((id) => window.host?.openSheet(id), sheets[1].id);
  await expect.poll(() => words(app)).toContain('Rent');
  await app.page.evaluate((id) => window.host?.openSheet(id), sheets[0].id);
  await expect
    .poll(async () => (await app.state())?.sheets?.map((one) => one.current))
    .toEqual([true, false]);
  expect((await app.state())?.zoom.percent).toBe(100);
});

test('a workbook with more sheets than the preview can list', async ({
  app,
}) => {
  const sheets = Object.fromEntries(
    Array.from({ length: 1001 }, (_, i) => [`Sheet${i + 1}`, [[i + 1]]]),
  );
  expect(await app.show('xlsx', xlsx(sheets))).toBe('drawn');
  const state = await app.state();
  expect(state?.originalCount).toBe(1001);
  expect(state?.sheets).toHaveLength(1000);
  expect(state?.sheets?.at(-1)?.name).toBe('Sheet1000');
});

// The outer page paints an SVG, and the viewer gets the pixels.
test('a chart and an SVG in a file are shown as pixels, sharp at every size', async ({
  app,
}) => {
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10"><rect width="20" height="10" fill="#00ff00"/></svg>';
  const file = docx('Hello', { svgs: [svg], chart: 'FF0000' });
  expect(await app.show('docx', file)).toBe('drawn');
  /** For each picture: its colour, its width, and how many pixels it has for each on the screen. */
  const pictures = () =>
    app.frame.evaluate(() =>
      [...document.querySelectorAll('img')].map((image) => {
        const { width } = image.getBoundingClientRect();
        const canvas = document.createElement('canvas');
        canvas.width = 200;
        canvas.height = 100;
        const context = canvas.getContext('2d');
        context?.drawImage(image, 0, 0, 200, 100);
        const { data } = context!.getImageData(0, 0, 200, 100);
        const count = [0, 0];
        for (let at = 0; at < data.length; at += 4)
          for (const color of [0, 1])
            if (data[at + color] > 200 && data[at + 1 - color] < 60)
              count[color] += 1;
        return {
          color: count[0] > count[1] ? 'red' : 'green',
          share: Math.max(...count) / 20_000,
          width: Math.round(width),
          sharp: image.naturalWidth / (width * devicePixelRatio),
        };
      }),
    );
  const before = await pictures();
  expect(before.map(({ color }) => color)).toEqual(['green', 'red']);
  expect(before[0].share).toBeGreaterThan(0.95);
  expect(before[1].share).toBeGreaterThan(0.1);
  for (const { sharp } of before) expect(sharp).toBeCloseTo(1, 1);

  await expect(async () => {
    await app.page.evaluate(() => window.host?.zoom('in'));
    expect((await pictures())[1].width).toBeGreaterThan(before[1].width * 2);
  }).toPass();
  await expect
    .poll(async () => (await pictures()).every(({ sharp }) => sharp > 0.9))
    .toBe(true);
});

test('a picture that a viewer paints anew is there at once', async ({
  app,
}) => {
  // office-engine does it for the background of a slide, for example.
  const script = `
    window.OfficeEngine = { mount: () => ({ controller: { subscribe() {}, snapshot: () => ({}) }, update() {} }) };
    const paint = () => new Promise((done) => {
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 300;
      canvas.getContext('2d').fillRect(0, 0, 150, 150);
      canvas.toBlob(done, 'image/jpeg');
    });
    (async () => {
      const from = performance.now();
      let picture;
      for (let turn = 0; turn < 5; turn += 1) picture = await paint();
      document.body.dataset.painted = picture.type;
      document.body.dataset.took = performance.now() - from;
      parent.postMessage({ file: 1, type: 'drawn' }, '*');
    })();`;
  // Chrome is slow only at some times.
  for (let turn = 0; turn < 3; turn += 1) {
    await app.show('pptx', pptx(['Hello']), { viewer: { script } });
    const { painted, took } = await app.frame.evaluate(() => ({
      ...document.body.dataset,
    }));
    expect(painted).toBe('image/jpeg');
    expect(Number(took)).toBeLessThan(1000);
  }
});

test('a PowerPoint file', async ({ app }) => {
  expect(await app.show('pptx', pptx(['Hello slide', 'The end']))).toBe(
    'drawn',
  );
  expect(await words(app)).toContain('Hello slide');
  expect(await app.state()).toMatchObject({
    place: { at: 1, count: 2 },
    sheets: null,
    zoom: { fit: 'page', canFitText: false },
  });
});

for (const rotation of [0, 90, 180, 270] as const)
  test(`a PDF file with selectable text at ${rotation} degrees`, async ({
    app,
  }) => {
    const file = pdf([{ text: ['Hello PDF'], rotation }, {}]);
    expect(await app.show('pdf', file)).toBe('drawn');
    expect(await words(app)).toContain('Hello PDF');
    expect((await app.state())?.place).toEqual({ at: 1, count: 2 });
    const { ink, paper, scale } = await app.frame.evaluate(() => {
      const canvas =
        document.querySelector<HTMLCanvasElement>('.pages canvas')!;
      const context = canvas.getContext('2d')!;
      const page = canvas.getBoundingClientRect();
      const scale = canvas.width / page.width;
      // The selectable text must cover the letters in the picture, even on a rotated page.
      const text = document
        .querySelector('.textLayer span')!
        .getBoundingClientRect();
      const { data } = context.getImageData(
        (text.left - page.left) * scale,
        (text.top - page.top) * scale,
        text.width * scale,
        text.height * scale,
      );
      return {
        ink: data.some(
          (value, at) => at % 4 === 0 && value < 100 && data[at + 3] === 255,
        ),
        paper: [...context.getImageData(0, 0, 1, 1).data],
        scale,
      };
    });
    expect(ink).toBe(true);
    expect(paper).toEqual([255, 255, 255, 255]);
    expect(scale).toBeGreaterThanOrEqual(1.9); // sharp on every screen
  });

test('a PDF counts only reachable pages and reports the original total', async ({
  app,
}) => {
  const pages = Array.from({ length: 5001 }, (_, index) => ({
    text: [`Page ${index + 1}`],
  }));
  expect(await app.show('pdf', pdf(pages))).toBe('drawn');
  await app.frame.evaluate(() => {
    const box = document.getElementById('file')!;
    box.scrollTop = box.scrollHeight;
  });
  await expect.poll(() => words(app)).toContain('Page 5000');
  expect(await app.state()).toMatchObject({
    place: { at: 5000, count: 5000 },
    originalCount: 5001,
  });
});

test('a workbook with the name of a Word file', async ({ app }) => {
  expect(await app.show('docx', BOOK)).toBe('drawn');
  expect((await app.state())?.sheets).toHaveLength(2);
  expect((await app.state())?.zoom.percent).toBe(100);
});

for (const picture of PICTURES)
  test(`a scan in a PDF, ${picture.filter}`, async ({ app }) => {
    expect(await app.show('pdf', pdf([{ picture }]))).toBe('drawn');
    // The picture is 200 pt wide and stands 72 pt from the left, 142 pt from
    // the top. In its middle is a black square, half as wide.
    const [edge, middle] = await app.frame.evaluate(() => {
      const canvas = document.querySelector('canvas')!;
      const perPoint = canvas.width / 595;
      const at = (x: number, y: number) =>
        canvas.getContext('2d')!.getImageData(x * perPoint, y * perPoint, 1, 1)
          .data[0];
      return [at(72 + 20, 142 + 20), at(72 + 100, 142 + 100)];
    });
    expect(edge).toBeGreaterThan(240);
    expect(middle).toBeLessThan(15);
  });

test('a scan whose decoder cannot be loaded is no white page', async ({
  app,
}) => {
  await app.page.route(/openjpeg_nowasm/, (route) => route.abort());
  await app.start('pdf', pdf([{ picture: PICTURES[0] }]));
  await expect
    .poll(async () => (await app.said()).at(-1), { timeout: 15_000 })
    .toEqual({ type: 'failed', reason: 'slow' });
});

test('the fonts of a file are there before it is laid out', async ({ app }) => {
  // Two fonts whose letters are not equally wide.
  const width = async (font: string) => {
    expect(await app.show('docx', docx('W'.repeat(20), { font }))).toBe(
      'drawn',
    );
    return app.frame.evaluate(() => {
      const range = document.createRange();
      const walker = document.createTreeWalker(
        document.querySelector('.de-page-body')!,
        NodeFilter.SHOW_TEXT,
      );
      range.selectNodeContents(walker.nextNode()!);
      const page = document.querySelector('.de-page')!.getBoundingClientRect();
      return range.getBoundingClientRect().width / page.width;
    });
  };
  // 20 letters at 12 pt on a page of 595.3 pt, by the widths in the fonts.
  expect(await width('Courier New')).toBeCloseTo((20 * 12 * 0.6) / 595.3, 2);
  expect(await width('Calibri')).toBeCloseTo((20 * 12 * 0.89) / 595.3, 2);
  expect(await width('Arial')).toBeCloseTo((20 * 12 * 0.944) / 595.3, 2);
});

test('a font that a PDF does not hold comes from the app', async ({ app }) => {
  await app.show('pdf', pdf([{ text: ['x'] }]));
  // The way PDF.js asks for Arial and Helvetica on a computer without them.
  const status = await app.frame.evaluate(async () => {
    const face = new FontFace(
      'our-sans',
      'local(No Such Font),url(pdf/standard_fonts/LiberationSans-Regular.ttf)',
    );
    document.fonts.add(face);
    await face.load();
    return [...document.fonts]
      .filter(({ family }) => family.includes('our-sans'))
      .map((font) => font.status);
  });
  expect(status).toContain('loaded');
});
