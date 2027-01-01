import { expect, test, type Page } from '@playwright/test';

import { openArtifact } from './chat';

const content = (page: Page) =>
  page.frameLocator('iframe[src*="mode=document"]').frameLocator('iframe');
const question = (page: Page) =>
  page.getByRole('dialog', { name: 'Open this link?' });

test('an HTML report keeps its own layout, table, pictures and page links', async ({
  page,
}) => {
  const image = encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40"><rect width="80" height="40" fill="red"/></svg>',
  );
  await openArtifact(page, {
    filename: 'Report.html',
    mime: 'text/html',
    kind: 'html',
    body: `<!doctype html><html><head><style>h1{color:maroon}</style></head><body>
      <h1>Report</h1><table data-chart="columns"><tr><th>Year</th><th>Sales</th></tr><tr><td>2025</td><td>15</td></tr></table>
      <img src="data:image/svg+xml,${image}" alt="Sample">
      <picture><source type="image/svg+xml" srcset="data:image/svg+xml,${image} 1x"><img alt="Chart"></picture>
      <a href="#notes">Footnotes</a><div style="height:160vh"></div>
      <p id="notes">End of report</p><a href="https://example.com/report">More</a></body></html>`,
  });
  const doc = content(page);
  await expect(doc.getByRole('heading')).toHaveCSS('color', 'rgb(128, 0, 0)');
  await expect(doc.locator('body')).toHaveCSS(
    'background-color',
    'rgb(255, 255, 255)',
  );
  await expect(doc.getByRole('cell', { name: '15' })).toBeVisible();
  await expect
    .poll(() =>
      doc
        .getByAltText('Sample')
        .evaluate((image: HTMLImageElement) => image.naturalWidth),
    )
    .toBeGreaterThan(0);
  await expect
    .poll(() =>
      doc
        .getByAltText('Chart')
        .evaluate((image: HTMLImageElement) => image.naturalWidth),
    )
    .toBe(80);
  // Chromium can report a newly opened panel as visible before accepting a press.
  await expect(async () => {
    await doc.getByText('Footnotes').click({ timeout: 2000 });
    await expect(doc.locator('#notes')).toBeInViewport({ timeout: 800 });
  }).toPass({ timeout: 8000 });
  await expect(question(page)).toHaveCount(0);
  await doc.getByText('More').click();
  await expect(question(page)).toContainText('https://example.com/report');
  await page.getByRole('button', { name: 'Cancel' }).click();
  await expect(question(page)).toHaveCount(0);
  await expect(doc.locator('#notes')).toBeInViewport();
});

test('a report draws the pictures queued while it loads', async ({ page }) => {
  const widths = Array.from({ length: 32 }, (_, n) => n + 10);
  const body = widths
    .map((width) => {
      const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="20"><rect width="${width}" height="20"/></svg>`;
      return `<img src="data:image/svg+xml,${encodeURIComponent(svg)}">`;
    })
    .join('');
  await openArtifact(page, {
    filename: 'Bars.html',
    mime: 'text/html',
    kind: 'html',
    body,
  });
  const images = content(page).locator('img');
  await expect(images).toHaveCount(widths.length);
  await expect
    .poll(() =>
      images.evaluateAll((items: HTMLImageElement[]) =>
        items.map((item) => item.naturalWidth),
      ),
    )
    .toEqual(widths);
});

test('a saved SVG drawing keeps its shapes and keyboard links', async ({
  page,
}) => {
  await openArtifact(page, {
    filename: 'Prices.svg',
    mime: 'image/svg+xml',
    kind: 'svg',
    body: '',
    spec: {
      svg: '<svg viewBox="0 0 200 60"><rect width="80" height="40" fill="red"/><a href="https://example.com/prices"><text x="10" y="24">Prices</text></a></svg>',
    },
  });
  const doc = content(page);
  await expect(doc.locator('rect')).toBeVisible();
  await doc.getByRole('link').press('Enter');
  await expect(question(page)).toContainText('https://example.com/prices');
});

test('a report keeps its language, reading direction and page styles', async ({
  page,
}) => {
  await openArtifact(page, {
    filename: 'Summary.html',
    mime: 'text/html',
    kind: 'html',
    body: `<!doctype html><html lang="ar" dir="rtl">
      <head><style>.summary h1 { font-size: 27px }</style></head>
      <body class="summary"><h1>التقرير</h1></body></html>`,
  });
  const doc = content(page);
  await expect(doc.getByRole('heading')).toHaveCSS('font-size', '27px');
  await expect(doc.locator('html')).toHaveAttribute('lang', 'ar');
  await expect(doc.getByRole('heading')).toHaveCSS('direction', 'rtl');
});

test('a saved Mermaid diagram is drawn in the document', async ({ page }) => {
  await openArtifact(page, {
    filename: 'Flow.mmd',
    mime: 'text/plain',
    kind: 'mermaid',
    body: '',
    spec: { source: 'flowchart LR\nA[Café] --> B[Restaurant]' },
  });
  const doc = content(page);
  await expect(doc.locator('svg').first()).toBeVisible({ timeout: 20000 });
  await expect(doc.locator('body')).toContainText('Café');
  await expect(doc.locator('body')).toContainText('Restaurant');
});

test('Markdown links ask the reader and preserve local navigation', async ({
  page,
}) => {
  await openArtifact(page, {
    filename: 'Guide.md',
    mime: 'text/markdown',
    body:
      '[More](https://example.com/guide)\n\n[Jump](#back-matter)\n\n' +
      'Read this paragraph.\n\n'.repeat(60) +
      '## Back matter',
  });
  await page.getByText('More', { exact: true }).last().click();
  await expect(question(page)).toContainText('https://example.com/guide');
  await page.getByRole('button', { name: 'Cancel' }).click();
  await page.getByText('Jump', { exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Back matter' }),
  ).toBeInViewport();
  await expect(question(page)).toHaveCount(0);
});

test('Markdown headings stay reachable when a name matches a generated suffix', async ({
  page,
}) => {
  await openArtifact(page, {
    filename: 'Notes.md',
    mime: 'text/markdown',
    body:
      '[Last section](#notes-1-1)\n\n## Notes\n\n## Notes\n\n' +
      'Details of the report.\n\n'.repeat(60) +
      '## Notes-1',
  });
  const last = page.getByRole('heading', { name: 'Notes-1', exact: true });
  await expect(last).not.toBeInViewport();
  await page.getByRole('button', { name: 'Last section' }).click();
  await expect(last).toBeInViewport();
});

test('a reader can open a linked picture after checking its address', async ({
  page,
  context,
}) => {
  const url = 'https://example.com/reports/plot.png?year=2025';
  const requests: string[] = [];
  await context.route(url, (route) => {
    requests.push(route.request().url());
    return route.fulfill({ contentType: 'text/plain', body: 'Plot' });
  });
  await openArtifact(page, {
    filename: 'Report.md',
    mime: 'text/markdown',
    body: `![Sales in 2025](${url})`,
  });
  await page.getByRole('button', { name: 'Sales in 2025' }).click();
  await expect(question(page)).toContainText(url);
  await expect(
    question(page).getByRole('button', { name: 'Cancel' }),
  ).toBeFocused();
  expect(requests).toEqual([]);
  const tab = context.waitForEvent('page');
  await question(page).getByRole('button', { name: 'Open link' }).click();
  const picture = await tab;
  await expect(picture).toHaveURL(url);
  expect(requests).toEqual([url]);
  await picture.close();
  await expect(question(page)).toHaveCount(0);
});
