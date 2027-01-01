/**
 * Files in an answer, from storage to the page in the side panel.
 *
 * `file-viewer/` tries the frame with bytes of its own. Here the backend stored
 * the file, and it comes to the frame the whole way: its card, the versions,
 * the download, the page at /api/file-viewer and the viewer.
 */

import { expect, test, type Page } from '@playwright/test';

import { docx, pdf, pptx, xlsx } from '../../file-viewer/files.js';
import { newUserContext } from '../../helpers/auth.js';
import { removeFiles, storeFiles } from '../../helpers/files.js';
import { resetDb } from '../../helpers/reset.js';

/** The file: it is drawn in a frame inside the preview's frame. */
const file = (page: Page) =>
  page
    .frameLocator('iframe[title="Preview of Report.docx"]')
    .frameLocator('iframe');

test('a stored file opens beside the chat, in every version, and again after a reload', async ({
  browser,
}) => {
  await resetDb();
  const { context, sub } = await newUserContext(browser);
  try {
    const chat = storeFiles(sub, [
      { name: 'Report.docx', data: docx('The first draft') },
      {
        name: 'Report.docx',
        data: docx([{ text: ['The final text'] }, { text: ['The end'] }]),
      },
    ]);
    const page = await context.newPage();
    const card = page.getByRole('button', { name: 'Report.docx', exact: true });
    const bar = page.locator('[data-slot="file-bar"]');

    await page.goto(`/c/${chat}`);
    await card.click();
    await expect(file(page).getByText('The final text')).toBeVisible();
    await expect(bar).toContainText('Page 1 of 2');
    await expect(bar).toContainText(/\d%/);

    await page
      .getByRole('combobox')
      .filter({ hasText: 'Version 2 (current)' })
      .click();
    await page.getByRole('option', { name: 'Version 1' }).click();
    await expect(file(page).getByText('The first draft')).toBeVisible();
    await expect(bar).toContainText('Page 1 of 1');

    await page.reload();
    await card.click();
    await expect(file(page).getByText('The final text')).toBeVisible();
  } finally {
    await context.close();
    removeFiles(sub);
  }
});

test('each reply opens its own draft when the filename stays the same', async ({
  browser,
}) => {
  await resetDb();
  const { context, sub } = await newUserContext(browser);
  try {
    const chat = storeFiles(
      sub,
      [
        { name: 'Report.docx', data: docx('First draft') },
        { name: 'Report.docx', data: docx('Published report') },
      ],
      { separateTurns: true },
    );
    const page = await context.newPage();
    await page.goto(`/c/${chat}`);
    await page.getByText('Read draft 1', { exact: true }).click();
    await expect(file(page).getByText('First draft')).toBeVisible();
    await page.getByText('Read draft 2', { exact: true }).click();
    await expect(file(page).getByText('Published report')).toBeVisible();
    await page.getByText('Read draft 1', { exact: true }).click();
    await expect(file(page).getByText('First draft')).toBeVisible();
  } finally {
    await context.close();
    removeFiles(sub);
  }
});

for (const { name, data, text } of [
  {
    name: 'Budget.xlsx',
    data: xlsx({ Costs: [['Rent', 1200]], Income: [['Salary', 4500]] }),
    text: 'Rent',
  },
  {
    name: 'Deck.pptx',
    data: pptx(['Quarterly review', 'Summary']),
    text: 'Quarterly review',
  },
  {
    name: 'Report.pdf',
    data: pdf([{ text: ['Annual report'] }]),
    text: 'Annual report',
  },
  {
    name: 'Page.html',
    data: Buffer.from('<h1>Progress report</h1>'),
    text: 'Progress report',
  },
]) {
  test(`opens the stored ${name} in the answer`, async ({ browser }) => {
    await resetDb();
    const { context, sub } = await newUserContext(browser);
    try {
      const chat = storeFiles(sub, [{ name, data }]);
      const page = await context.newPage();
      await page.goto(`/c/${chat}`);
      await page.getByRole('button', { name, exact: true }).click();
      const content = page
        .frameLocator('iframe[src*="/api/file-viewer"]')
        .frameLocator('iframe');
      await expect(content.locator('body')).toContainText(text);
      if (name.endsWith('.xlsx')) {
        await page.getByRole('tab', { name: 'Income' }).click();
        await expect(content.locator('body')).toContainText('Salary');
      }
    } finally {
      await context.close();
      removeFiles(sub);
    }
  });
}
