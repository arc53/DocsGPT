import { type App, expect, script, test } from './app';

const FEES = `<table data-chart="stacked">
  <caption>Late fees by quarter <small>EUR, 2026</small></caption>
  <thead><tr><th>Quarter<th>Baltic<th>Nordline<th>Kestrel</thead>
  <tbody><tr><td>Q1<td>4,500<td>3,600<td>2,500<tr><td>Q2<td>6,000<td>4,400<td>3,200
  <tr><td>Q3<td>7,400<td>5,100<td>3,000</table>`;

const bars = (app: App) => app.frame.locator('.chart-plot rect');
const tooltip = (app: App) => app.frame.locator('.chart-tooltip');

for (const scripts of [true, false])
  test(`a table becomes a chart, scripts ${scripts ? 'on' : 'off'}`, async ({
    app,
  }) => {
    await app.show(FEES, { scripts });
    await expect(bars(app)).toHaveCount(9);
    expect(await app.events()).toEqual([['charts', 1]]);
    await expect(app.frame.locator('.title')).toHaveText(
      'Late fees by quarter EUR, 2026',
    );

    const plot = app.frame.locator('.chart-plot');
    const height = await app.height();
    const box = await app.place('.chart-plot');
    await app.page.mouse.move(box.x + box.width * 0.52, box.y + 100);
    await expect(tooltip(app)).toHaveText(
      'Q2Baltic6,000Nordline4,400Kestrel3,200',
    );
    // The tooltip makes the page no taller.
    expect(
      await app.frame.evaluate(() => document.documentElement.scrollHeight),
    ).toBe(height);
    // A driven mouse that leaves the frame is not told to it in Chromium.
    await plot.dispatchEvent('pointerleave', { pointerType: 'mouse' });
    await expect(tooltip(app)).toBeHidden();

    await app.frame.locator('.chart-legend button').first().click();
    await expect(bars(app)).toHaveCount(6);
  });

test('a press on the legend counts when the chart is drawn again during it', async ({
  app,
}) => {
  await app.show(FEES);
  await app.frame.locator('.chart-legend button').first().hover();
  await app.page.mouse.down();
  await app.frame.evaluate(() => {
    const quarter = document.querySelector('td');
    if (quarter) quarter.textContent = 'Winter';
  });
  await expect(app.frame.locator('.chart-plot svg')).toContainText('Winter');
  await app.page.mouse.up();
  await expect(bars(app)).toHaveCount(6);
});

test('the arrow keys go through a chart and read it out', async ({ app }) => {
  await app.show(FEES);
  const plot = app.frame.locator('.chart-plot');
  await plot.click({ position: { x: 100, y: 100 } });
  await plot.click({ position: { x: 100, y: 100 } });
  for (let i = 0; i < 4; i++) await app.page.keyboard.press('ArrowRight');
  await expect(plot).toHaveAttribute(
    'aria-valuetext',
    'Q3: Baltic 7,400, Nordline 5,100, Kestrel 3,000',
  );
  await app.page.keyboard.press('Escape');
  await expect(tooltip(app)).toBeHidden();
});

test('shows its table, and gives a CSV and a light picture', async ({
  app,
}) => {
  await app.show(FEES.replace('Q3', '=HYPERLINK(1)'), { dark: true });
  await app.page.evaluate(() => window.visual?.showAsTable(true));
  await expect(app.frame.locator('table')).toBeVisible();
  await expect(app.frame.locator('.chart-plot')).toBeHidden();
  await app.page.evaluate(() => window.visual?.showAsTable(false));
  await expect(app.frame.locator('.chart-plot')).toBeVisible();

  const csv = await app.page.evaluate(() => window.visual?.exportChart('csv'));
  expect(csv?.split('\n')).toEqual([
    '"Quarter","Baltic","Nordline","Kestrel"',
    '"Q1","4500","3600","2500"',
    '"Q2","6000","4400","3200"',
    '"\'=HYPERLINK(1)","7400","5100","3000"',
  ]);

  const png = await app.page.evaluate(() => window.visual?.exportChart('png'));
  const pixels = await app.page.evaluate(async (url) => {
    const image = new Image();
    image.src = url ?? '';
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = image.width;
    canvas.height = image.height;
    const context = canvas.getContext('2d') as CanvasRenderingContext2D;
    context.drawImage(image, 0, 0);
    const { data } = context.getImageData(0, 0, image.width, image.height);
    const colors = new Set<string>();
    for (let i = 0; i < data.length; i += 4)
      colors.add([...data.slice(i, i + 3)].join());
    return {
      width: image.width,
      ground: [...data.slice(0, 4)],
      purple: colors.has('125,84,209'),
    };
  }, png);
  expect(pixels).toEqual({
    width: 1440,
    ground: [255, 255, 255, 255],
    purple: true, // the light --chart-1
  });
});

test('a picture asked for during another one is its own', async ({ app }) => {
  await app.show(`${FEES}<p>x</p>${FEES.replaceAll('00', '50')}`);
  const areOwn = await app.page.evaluate(async () => {
    const picture = (chart: number) => window.visual?.exportChart('png', chart);
    const own = [await picture(0), await picture(1)];
    void picture(0);
    void picture(0);
    const again = [await picture(0), await picture(1)];
    return again.map((one, i) => !!one && one === own[i]);
  });
  expect(areOwn).toEqual([true, true]);
});

test('a CSV has plain numbers in any language', async ({ app }) => {
  await app.show(
    `<table data-chart="line" lang="de"><tr><th>Monat<th>Gebühr<th>Anteil
    <tr><td>Jan<td>18.400,50 €<td>38 %<tr><td>Feb<td>−900 €<td>4,5 %</table>`,
    { scripts: false },
  );
  expect(await app.page.evaluate(() => window.visual?.exportChart('csv'))).toBe(
    '"Monat","Gebühr (€)","Anteil (%)"\n"Jan","18400.50","38"\n"Feb","-900","4.5"',
  );
});

test('the first picture of a chart has our letters', async ({ app }) => {
  // Digits: they have other widths in every font that a system has.
  const title = '0123456789 0123456789 0123456789 0123456789';
  await app.show(
    `<table data-chart="bars"><caption>${title}</caption><tr><th>A<th>B<tr><td>x<td>5</table>`,
  );
  const png = await app.page.evaluate(() => window.visual?.exportChart('png'));
  const { picture, ours, others } = await app.page.evaluate(
    async ([url, text]) => {
      const image = new Image();
      image.src = url;
      await image.decode();
      const canvas = document.createElement('canvas');
      canvas.width = image.width;
      canvas.height = 34;
      const pen = canvas.getContext('2d') as CanvasRenderingContext2D;
      pen.drawImage(image, 0, -40); // the line of the title
      const { data } = pen.getImageData(0, 0, canvas.width, canvas.height);
      let end = 0;
      for (let i = 0; i < data.length; i += 4)
        if (data[i] < 128) end = Math.max(end, (i / 4) % canvas.width);

      await document.fonts.load('600 28px Inter');
      const endIn = (font: string) => {
        pen.font = `600 28px ${font}`; // a picture is twice as big as the chart
        return 32 + pen.measureText(text).actualBoundingBoxRight;
      };
      return {
        picture: end,
        ours: endIn('Inter'),
        others: [endIn('sans-serif'), endIn('system-ui')],
      };
    },
    [png ?? '', title],
  );
  for (const other of others) expect(Math.abs(other - ours)).toBeGreaterThan(8);
  expect(Math.abs(picture - ours)).toBeLessThan(4);
});

test('a CSV holds no formula, whatever its first line or a message says', async ({
  app,
}) => {
  const csv = () => app.page.evaluate(() => window.visual?.exportChart('csv'));
  const table = `<table data-chart="bars"><tr><th>sep=|<tr><td>Jan|=1+1<tr><td>Feb|=HYPERLINK(A1)</table>`;
  await app.show(table, { scripts: false });
  expect(await csv()).toBe(`"'sep=|"\n"Jan|'=1+1"\n"Feb|'=HYPERLINK(A1)"`);

  await app.show(
    table +
      script(
        `let id = 1; addEventListener('message', ({ data }) => { if (data.id) id = data.id + 1 });
        setInterval(() => { for (const data of ['""=1+1', [['=1+1'], ['sep=|']], [[{}]]])
          parent.postMessage({ visual: 1, type: 'export', id, format: 'csv', data }, '*') }, 20)`,
      ),
  );
  for (let i = 0; i < 9; i++)
    expect((await csv()) ?? '').not.toMatch(/(^|[",;|\n])[=@]|^"?sep=/i);
});

test('writes the amounts of a single strip in its picture', async ({ app }) => {
  await app.show(
    '<table data-chart="share"><tr><th>Status<th>Fees<tr><td>Paid<td>22<tr><td>Open<td>11<tr><td>Disputed<td>7</table>',
  );
  const legend = app.frame.locator('.chart-legend button');
  await expect(legend.first()).toHaveText('Paid55% · 22');
  await legend.last().click();
  await app.frame.evaluate(() => {
    const { prototype } = HTMLImageElement;
    const source = Object.getOwnPropertyDescriptor(prototype, 'src');
    Object.defineProperty(prototype, 'src', {
      set(address: string) {
        document.title = address;
        source?.set?.call(this, address);
      },
    });
  });
  await app.page.evaluate(() => window.visual?.exportChart('png'));
  const picture = await app.frame.evaluate(() => {
    const [, svg = ''] = document.title.split(',');
    const page = new DOMParser().parseFromString(
      decodeURIComponent(svg),
      'image/svg+xml',
    );
    return [...page.querySelectorAll('text')].map((text) => text.textContent);
  });
  expect(picture.join(' ')).toContain('Paid 67% · 22 Open 33% · 11');
});

for (const width of [330, 720])
  test(`no label leaves a chart that is ${width}px wide`, async ({ app }) => {
    await app.page.evaluate((px) => {
      const box = document.getElementById('box');
      if (box) box.style.width = `${px + 16}px`; // 8px of the frame on each side
    }, width);
    const rows = (values: string[]) =>
      values
        .map(
          (value, i) =>
            `<tr${i ? '' : ' data-focus'}><td>${'ABC'[i]}<td>${value}`,
        )
        .join('');
    const head = '<tr><th>Month<th>Late fees';
    for (const kind of ['columns', 'bars', 'line'])
      for (const values of [
        ['1,250.5', '1,000', '111'],
        ['13,400', '15,000', '11,111'],
        ['-13,400', '-1,000', '-1,250.5'],
      ]) {
        await app.show(
          `<table data-chart="${kind}">${head}${rows(values)}</table>`,
        );
        const labels = await app.frame.evaluate(() => {
          const plot = document.querySelector<HTMLElement>('.chart-plot');
          const wide = plot?.clientWidth ?? 0;
          return [...(plot?.querySelectorAll('text') ?? [])].map((text) => {
            // Not getBBox(): Firefox makes its box 2px wider on each side.
            const drawn = text.getComputedTextLength();
            const share = { middle: 0.5, end: 1 }[
              text.getAttribute('text-anchor') ?? ''
            ];
            const left = Number(text.getAttribute('x')) - drawn * (share ?? 0);
            return {
              text: text.textContent,
              wide,
              out: Math.max(-left, left + drawn - wide),
            };
          });
        });
        expect(labels.length).toBeGreaterThan(3);
        expect(labels[0].wide).toBe(width);
        expect(
          labels.filter(({ out }) => out > 0.5),
          `${kind} ${values.join(' ')}`,
        ).toEqual([]);
      }
  });

test('a zero stays in a chart whose other numbers are below zero', async ({
  app,
}) => {
  for (const [head, ...rows] of [
    ['<th>Change', '<td>-12.4%', '<td>0%', '<td>n/a'],
    ['<th>2025<th>2026', '<td>-9%<td>-4%', '<td>0%<td>0%', '<td><td>-1%'],
  ]) {
    await app.show(
      `<table data-chart="bars"><tr><th>Team${head}${rows
        .map((cells, i) => `<tr><td>${'ABC'[i]}${cells}`)
        .join('')}</table>`,
    );
    const { ends, right } = await app.frame
      .locator('.chart-plot')
      .evaluate((plot) => ({
        ends: [...plot.querySelectorAll('text')].map(
          (text) => text.getBoundingClientRect().right,
        ),
        right: plot.getBoundingClientRect().right,
      }));
    expect(ends.length).toBeGreaterThan(5);
    expect(Math.max(...ends)).toBeLessThan(right);
  }
});

test('a new theme or width needs no second chart', async ({ app }) => {
  await app.show(FEES);
  const fill = () =>
    app.frame.evaluate(() => {
      const bar = document.querySelector('.chart-plot rect');
      return bar && getComputedStyle(bar).fill;
    });
  const light = await fill();
  await app.page.evaluate(() => window.visual?.setTheme(window.theme('dark')));
  await expect.poll(fill).not.toBe(light);

  await app.page.evaluate(() => {
    const box = document.getElementById('box');
    if (box) box.style.width = '340px';
  });
  await expect
    .poll(() =>
      app.frame.evaluate(() => {
        const drawing = document.querySelector('.chart-plot svg');
        return (
          Number(drawing?.getAttribute('width')) -
          (drawing?.parentElement?.clientWidth ?? 0)
        );
      }),
    )
    .toBe(0);
  await expect(app.frame.locator('.chart')).toHaveCount(1);
});

test('follows a script that fills or replaces its table', async ({ app }) => {
  await app.show(
    `<input id=days type=range min=1 max=9 value=3><table data-chart="bars" id=t><thead><tr><th>Day<th>Fee</thead><tbody id=rows></table>
    <button id=go onclick="t.outerHTML = '<table data-chart=bars><tr><th>A<th>B<tr><td>new<td>9</table>'">x</button>${script(
      "const fill = () => { rows.innerHTML = Array.from({length: days.value}, (_, i) => `<tr><td>Day ${i + 1}<td>${(i + 1) * 100}`).join('') }; days.oninput = fill; fill()",
    )}`,
  );
  await expect(bars(app)).toHaveCount(3);
  await app.frame.locator('#days').fill('5');
  await expect(bars(app)).toHaveCount(5);
  await app.frame.click('#go');
  await expect(app.frame.locator('.chart')).toHaveCount(1);
  await expect(app.frame.locator('.chart-plot svg')).toContainText('new');
});

test('draws a table again however often a script replaces it', async ({
  app,
}) => {
  await app.show(`<div id=box>${FEES}</div>`);
  await app.frame.evaluate(async (html) => {
    const box = document.getElementById('box');
    for (let i = 0; box && i < 120; i++) {
      box.innerHTML = html;
      await new Promise(requestAnimationFrame);
    }
  }, FEES);
  await expect(bars(app)).toHaveCount(9);
});

test('a table in a cell of another one leaves both', async ({ app }) => {
  await app.show(
    '<table id=t1><tr><th>A<th>B<tr><td>outer<td><table id=t2><tr><td>inner</table></table>',
  );
  await expect(app.frame.locator('#t1')).toContainText('outer');
  await expect(app.frame.locator('#t1 #t2')).toHaveText('inner');
  await expect(app.frame.locator('figure.table')).toHaveCount(2);
});

const HIDING: Record<string, [string, string]> = {
  'the hidden attribute': ['hidden', 'table.hidden = !on'],
  'its style': [
    'style="display: none"',
    "table.style.display = on ? '' : 'none'",
  ],
  'a class': ['class="off"', "table.className = on ? '' : 'off'"],
  'a class of the page': [
    '',
    "document.body.className = document.body.className === 'one' ? 'two' : 'one'",
  ],
};
for (const [how, [first, code]] of Object.entries(HIDING))
  for (const chart of ['', 'data-chart=bars'])
    test(`tabs switch two ${chart ? 'charts' : 'tables'} by ${how}`, async ({
      app,
    }) => {
      const table = (id: string, name: string, more = '') =>
        `<table id=${id} ${chart} ${more}><caption>${name}</caption><tr><th>A<th>B<tr><td>x<td>3</table>`;
      await app.show(
        `<style>.off, .one #t2, .two #t1 { display: none }</style><button id=go>x</button>
        ${table('t1', 'By month')}${table('t2', 'By carrier', first)}${script(
          `if (${!first}) document.body.className = 'one';
          let second = false;
          go.onclick = () => { second = !second; for (const table of [t1, t2]) { const on = (table === t2) === second; ${code}${first ? '' : '; break'} } }`,
        )}`,
      );
      const shown = app.frame.locator('.title').filter({ visible: true });
      const drawn = app.frame.locator('.chart-plot rect').filter({
        visible: true,
      });
      for (const name of ['By month', 'By carrier', 'By month']) {
        await expect(shown).toHaveText([name]);
        await expect(drawn).toHaveCount(chart ? 1 : 0);
        await app.frame.click('#go');
      }
    });

test('shows the table when there is nothing to draw', async ({ app }) => {
  await app.show(
    '<table data-chart="columns"><tr><th>A<th>B<tr><td>x<td>none</table>',
  );
  await expect(app.frame.locator('.chart table')).toBeVisible();
  await expect(app.frame.locator('.chart-plot')).toBeHidden();
});

test('shows the table when a row has lost its name', async ({ app }) => {
  // What a browser makes of <tr>Sep</td>: the name is before the table.
  await app.show(
    '<table data-chart="columns"><tr><th>Month<th>Fees<tr><td>Aug<td>8,900<tr>Sep</td><td>12,600</td></tr></table>',
  );
  await expect(app.frame.locator('.chart table')).toContainText('12,600');
  await expect(app.frame.locator('.chart table')).toBeVisible();
  await expect(app.frame.locator('.chart-plot')).toBeHidden();
});

test('draws the first row of a table without a head', async ({ app }) => {
  await app.show(
    '<table data-chart="columns"><tr><td>Jan<td>4,200<tr><td>Feb<td>3,900</table>',
  );
  await expect(bars(app)).toHaveCount(2);

  await app.show(
    '<table data-chart="columns"><tr><td>Month<td>2025<td>2026<tr><td>Jan<td>3,100<td>4,200</table>',
  );
  await expect(bars(app)).toHaveCount(2);
  await expect(app.frame.locator('.chart-legend')).toContainText('2025');
});

test('a mark on every row or every column marks nothing', async ({ app }) => {
  await app.show(
    '<table data-chart="grouped"><tr><th>Name<th data-focus>Q1<th data-focus>Q2<tr><td>A<td>1<td>2<tr><td>B<td>3<td>4</table>',
  );
  const colors = await bars(app).evaluateAll((all) =>
    all.map((bar) => bar.getAttribute('fill')),
  );
  expect(new Set(colors).size).toBe(2);

  await app.show(
    '<table data-chart="columns"><tr><th>Name<th>Fees<tr data-focus><td>A<td>1<tr data-focus><td>B<td>9</table>',
  );
  // The number on the plot is the highest one's, not the first marked one's.
  await expect(app.frame.locator('.chart-plot svg')).toContainText(/9$/);
});

test('a mark on a cell counts for its row', async ({ app }) => {
  const fills = () =>
    bars(app).evaluateAll((all) => all.map((bar) => bar.getAttribute('fill')));
  await app.show(
    '<table data-chart="bars"><tr><th>Name<th>Change<tr><td>A<td data-tone="bad">+38%<tr><td data-tone="good">B<td>-7%</table>',
  );
  expect(await fills()).toEqual(['var(--destructive)', 'var(--success)']);

  await app.show(
    '<table data-chart="columns"><tr><th>Month<th>Fees<tr><td>Aug<td data-focus>8,900<tr><td>Sep<td>12,600</table>',
  );
  expect(await fills()).toEqual(['var(--chart-1)', 'var(--chart-quiet)']);
  await expect(app.frame.locator('.chart-plot svg')).toContainText('8,900');
});

test('reads thousands with the sign the language has for decimals', async ({
  app,
}) => {
  await app.show(
    '<table data-chart="line" lang="de"><tr><th>Quartal<th>Gesamt<tr><td>Q1<td>38,450<tr><td>Q2<td>41,250<tr><td>Q3<td>47,450</table>',
  );
  await expect(app.frame.locator('.chart-plot svg')).toContainText('40,000');

  await app.show(
    '<table data-chart="line" lang="de"><tr><th>Tag<th>Kurs<tr><td>1<td>1,083<tr><td>2<td>1,091<tr><td>3<td>1,100</table>',
  );
  await expect(app.frame.locator('.chart-plot svg')).not.toContainText('000');

  await app.show(
    '<table data-chart="columns" lang="en"><tr><th>Day<th>Weight in kg<tr><td>Mon<td>1.250<tr><td>Tue<td>1.500<tr><td>Wed<td>1.620</table>',
  );
  await expect(app.frame.locator('.chart-plot svg')).toContainText('0.5');
});

test('writes a bare number from a script as the axis does', async ({ app }) => {
  await app.show(
    '<table data-chart="columns"><tr><th>Day<th>Fee<tr><td>5<td>888<tr><td>10<td>1775</table>',
  );
  await expect(app.frame.locator('.chart-plot svg')).toContainText('1,775');
});

test('gives the name of a card or a step a line of its own', async ({
  app,
}) => {
  await app.show(
    '<div class="card"><b>Accepted</b>Payment in <b>14</b> days</div><div class="card"><b>S</b>pecific</div><div class="card"><b>Plan S</b>€9 a month</div><div class="card"><b>5</b>% off</div><div class="card"><b>Payment</b><small>14 days later</small>Funds arrive</div><div class="card"><b>9</b><small>kg</small></div><ol class="steps"><li><strong>Filed</strong>By day 30</li></ol>',
  );
  expect(
    await app.frame.evaluate(() => document.body.innerText.split(/\n+/)),
  ).toEqual([
    'Accepted',
    'Payment in 14 days',
    'Specific',
    'Plan S',
    '€9 a month',
    '5% off',
    'Payment',
    '14 days later',
    'Funds arrive',
    '9kg',
    'Filed',
    'By day 30',
  ]);
});

test('text in a table never becomes markup', async ({ app }) => {
  await app.show(
    '<table data-chart="bars"><tr><th>A<th>B<tr><td>&lt;img src=x&gt;<td>5<tr><td>y<td>6</table>',
  );
  await expect(bars(app)).toHaveCount(2);
  await expect(app.frame.locator('img')).toHaveCount(0);
});
