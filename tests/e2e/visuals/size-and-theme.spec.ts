import { expect, script, test } from './app';

const top = (id: string) =>
  Math.round(document.getElementById(id)?.getBoundingClientRect().top ?? 0);

test('is as tall as its page, and its text lines up with the answer', async ({
  app,
}) => {
  await app.show('<p id=p>text</p><div style="height: 400px"></div>');
  const page = await app.frame.evaluate(
    () => document.documentElement.scrollHeight,
  );
  expect(await app.height()).toBe(page);
  expect(page).toBeGreaterThan(400);
  const left = await app.page.evaluate(
    () => document.getElementById('before')?.getBoundingClientRect().left,
  );
  expect((await app.frame.locator('#p').boundingBox())?.x).toBe(left);
});

test('its first and last part have no outer space, the parts in them keep theirs', async ({
  app,
}) => {
  await app.show(
    `${script('')}<h3>x</h3><div><h3>x</h3><h3>x</h3></div><h3>x</h3>${script('')}`,
  );
  expect(
    await app.frame.evaluate(() =>
      [...document.querySelectorAll('h3')].map((part) => {
        const { marginTop, marginBottom } = getComputedStyle(part);
        return `${marginTop} ${marginBottom}`;
      }),
    ),
  ).toEqual(['0px 8px', '16px 8px', '16px 8px', '16px 0px']);
});

test('follows its page', async ({ app }) => {
  await app.show('<div id=d style="height: 100px">x</div>');
  const before = await app.height();
  await app.frame.evaluate(() => {
    const box = document.getElementById('d');
    if (box) box.style.height = '300px';
  });
  await expect.poll(() => app.height()).toBe(before + 200);
});

test('the text below moves once, and never again', async ({ app }) => {
  const HTML = '<div style="height: 200px">x</div>';
  const places = async () => {
    await app.page.evaluate((read) => {
      const seen: number[] = [];
      (window as unknown as { seen: number[] }).seen = seen;
      const measure = new Function(`return ${read}`)() as typeof top;
      const look = () => {
        const place = measure('after');
        if (place !== seen.at(-1)) seen.push(place);
        requestAnimationFrame(look);
      };
      look();
    }, top.toString());
    await app.show(HTML, { id: 'known' });
    await app.page.waitForTimeout(600);
    return app.page.evaluate(
      () => (window as unknown as { seen: number[] }).seen.length,
    );
  };
  expect(await places()).toBeLessThanOrEqual(3); // before, the first height, drawn
  await app.page.evaluate(() => window.visual?.destroy());
  const height = await app.page.evaluate(() =>
    localStorage.getItem('visualHeights'),
  );
  expect(height).toContain('known');
  await app.start(HTML, { id: 'known' });
  expect(await app.height()).toBeGreaterThan(200); // before anything is drawn
});

// With other widths a label can need one line more, so the chart grew a moment
// after it was shown.
test('charts are first shown with the font of the app', async ({ app }) => {
  await app.page.evaluate(() => {
    const column = document.getElementById('box')?.parentElement;
    if (column) column.style.width = '804px';
  });
  const names =
    'Baltic Haul,Nordline,Transalp,Kestrel,Ostrel,Vantaa Cargo,Rhein Express,Porto Lines,Alba Freight';
  const rows = names
    .split(',')
    .map((name) => `<tr><td>${name}<td>4,500<td>6,000<td>13,400`);
  await app.show(
    `<table data-chart="grouped"><caption>Late fees</caption><thead><tr><th>Carrier<th>Q1<th>Q2<th>Q3</thead><tbody>${rows.join('')}</table>`,
  );
  const shown = await app.height();
  await app.page.waitForTimeout(400);
  expect(await app.height()).toBe(shown);
});

test('does not remember a height the reader made', async ({ app }) => {
  await app.show(
    `<button id=b onclick="d.style.height = '500px'">x</button><div id=d></div>`,
    { id: 'opened' },
  );
  await app.page.waitForTimeout(500);
  const stored = () =>
    app.page.evaluate(() => localStorage.getItem('visualHeights'));
  const before = await stored();
  // The driven Firefox can lose the first click after the app had the focus.
  await app.frame.click('#b');
  await app.frame.click('#b');
  await expect.poll(() => app.height()).toBeGreaterThan(500);
  await app.page.waitForTimeout(500);
  expect(await stored()).toBe(before);
});

test.describe('a page that takes its size from the frame', () => {
  const CASES: Record<string, string> = {
    'min-height: 100vh': '<style>body{min-height:100vh}</style>x',
    'taller than the frame, set by a script': `<div id=q>x</div>${script(
      "q.style.height = 'calc(100vh + 20px)'",
    )}`,
    'jumping between two heights': `<p>x</p><div id=q></div>${script(
      "setInterval(() => { q.style.height = (innerHeight > 150 ? 100 : 200) + 'px' }, 30)",
    )}`,
  };
  for (const [name, html] of Object.entries(CASES))
    test(`comes to rest: ${name}`, async ({ app }) => {
      await app.show(html);
      await app.page.waitForTimeout(2500);
      const height = await app.height();
      await app.page.waitForTimeout(700);
      expect(await app.height()).toBe(height);
      expect(height).toBeLessThan(3000);
    });
});

test.describe('the theme', () => {
  const color = (variable: string) =>
    getComputedStyle(document.documentElement).getPropertyValue(variable);

  test('is there before the first script, and changes without a restart', async ({
    app,
  }) => {
    await app.show(
      `<p>x</p>${script(
        `window.first = getComputedStyle(document.documentElement).getPropertyValue('--background');
        window.changes = 0; addEventListener('themechange', () => changes++)`,
      )}`,
      { dark: true },
    );
    const page = () =>
      app.frame.evaluate(() => {
        const { first, changes } = window as unknown as {
          first: string;
          changes: number;
        };
        return {
          first,
          changes,
          ground: getComputedStyle(document.body).backgroundColor,
          text: getComputedStyle(document.body).color,
          scheme: getComputedStyle(document.documentElement).colorScheme,
        };
      });
    expect(await page()).toEqual({
      first: '#222327',
      changes: 1, // the font
      ground: 'rgba(0, 0, 0, 0)',
      text: 'rgb(250, 250, 250)',
      scheme: 'dark',
    });
    await app.page.evaluate(() =>
      window.visual?.setTheme(window.theme('light')),
    );
    await expect
      .poll(page)
      .toMatchObject({ changes: 2, text: 'rgb(23, 23, 23)', scheme: 'light' });
  });

  test('has the real colours and the font of the app', async ({ app }) => {
    await app.show('<p>x</p>');
    const values = await app.frame.evaluate(
      ([read]) => {
        const value = new Function(`return ${read}`)() as (
          name: string,
        ) => string;
        return Object.fromEntries(
          [
            '--primary',
            '--accent',
            '--hover',
            '--chart-1',
            '--chart-5',
            '--chart-8',
            '--chart-other',
          ].map((name) => [name, value(name)]),
        );
      },
      [color.toString()],
    );
    expect(values).toEqual({
      '--primary': '#7d54d1',
      '--accent': '#7d54d1',
      '--hover': '#ececec',
      '--chart-1': '#7d54d1',
      '--chart-5': '#ef4444',
      '--chart-8': '#22458f',
      '--chart-other': '#6b6b6b',
    });
    expect(
      await app.frame.evaluate(() => [
        getComputedStyle(document.body).fontFamily,
        [...document.fonts].map((font) => `${font.family} ${font.status}`),
      ]),
    ).toEqual([expect.stringMatching(/^"?Inter/), ['Inter loaded']]);
  });

  test('cannot be left unreadable by the visual', async ({ app }) => {
    await app.show(
      '<style>html,body{background:#000;color:#000;margin:90px}</style><p>x</p>',
    );
    expect(
      await app.frame.evaluate(() => {
        const { backgroundColor, color, margin } = getComputedStyle(
          document.body,
        );
        return [backgroundColor, color, margin];
      }),
    ).toEqual(['rgba(0, 0, 0, 0)', 'rgb(23, 23, 23)', '0px']);
  });
});

test('keeps running when its box becomes a dialog', async ({ app }) => {
  await app.page.evaluate(() => {
    const box = document.getElementById('box') as HTMLElement;
    const dialog = document.createElement('dialog');
    dialog.style.cssText =
      'display:block;position:static;border:0;padding:0;margin:0;max-width:none';
    box.replaceWith(dialog);
    dialog.append(box);
  });
  await app.show(
    `<button id=b onclick="b.textContent = ++n">0</button><div style="height: 900px"></div>${script(
      'let n = 0; window.started = performance.timeOrigin',
    )}`,
  );
  await app.frame.evaluate(() => document.getElementById('b')?.click());
  const started = await app.frame.evaluate(() => performance.timeOrigin);
  await app.page.evaluate(() => {
    const dialog = document.querySelector('dialog') as HTMLDialogElement;
    dialog.style.cssText = 'width:900px;max-height:80vh;overflow:auto';
    dialog.showModal();
  });
  await expect
    .poll(() => app.frame.evaluate(() => innerWidth))
    .toBeGreaterThan(800);
  expect(
    await app.frame.evaluate(() => [
      document.getElementById('b')?.textContent,
      performance.timeOrigin,
    ]),
  ).toEqual(['1', started]);
});

test('keys: two belong to the app, the rest stays in the visual', async ({
  app,
}) => {
  await app.page.evaluate(() => {
    const page = window as unknown as { keys: string[] };
    page.keys = [];
    addEventListener('keydown', ({ key }) => page.keys.push(key));
  });
  await app.show(
    `<input id=i>${script("addEventListener('keydown', (e) => e.stopImmediatePropagation(), true)")}`,
  );
  await app.page.focus('#message');
  await app.frame.click('#i');
  await app.frame.click('#i');
  await app.page.keyboard.type('ab');
  await app.page.keyboard.press('Escape');
  await app.page.keyboard.press('Control+k');
  await expect
    .poll(async () => (await app.events()).filter(([type]) => type === 'key'))
    .toEqual([
      ['key', 'Escape'],
      ['key', 'Search'],
    ]);
  expect((await app.events()).some(([type]) => type === 'pressed')).toBe(true);
  expect(await app.frame.inputValue('#i')).toBe('ab');
  expect(
    await app.page.evaluate(
      () => (window as unknown as { keys: string[] }).keys,
    ),
  ).toEqual([]);
});
