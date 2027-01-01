// The preview in the app: opening links and downloading the original.
// The whole app runs here, with one chat that is made up below.

import { readFile } from 'node:fs/promises';

import { expect, type Page, test } from '@playwright/test';

import { openArtifact } from './chat';
import { docx, pdf } from './files';

const REPORT = {
  filename: 'Report.docx',
  mime: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  body: docx('Hello', { links: ['https://example.com/'] }),
};

async function open(page: Page, report = REPORT) {
  await openArtifact(page, report);
  await expect(page.locator('[data-slot="file-bar"]')).toBeVisible({
    timeout: 30_000,
  });
}

test('a limited preview still downloads the whole PDF', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  const body = pdf(Array.from({ length: 5001 }, () => ({})));
  await open(page, {
    filename: 'Report.pdf',
    mime: 'application/pdf',
    body,
  });
  const bar = page.locator('[data-slot="file-bar"]');
  await expect(bar.getByRole('status')).toContainText(
    'first 5,000 of 5,001 pages',
  );
  await expect(bar).toContainText('Page 1 of 5000');
  const downloaded = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download', exact: true }).click();
  const file = await downloaded;
  expect(file.suggestedFilename()).toBe('Report.pdf');
  expect((await readFile(await file.path())).equals(body)).toBe(true);
});

const file = (page: Page) => page.getByTitle('Preview of Report.docx');
const question = (page: Page) =>
  page.getByRole('dialog', { name: 'Open this link?' });
/** Where the keyboard is: "file", or the role or name of an element. */
const keyboard = (page: Page) =>
  page.evaluate(() => {
    const { activeElement: element } = document;
    if (element?.tagName === 'IFRAME') return 'file';
    return element?.getAttribute('role') ?? element?.tagName;
  });

/** A frame that was just shown gets no press before it is painted. */
async function press(page: Page) {
  await expect(async () => {
    const { x, y, width, height } = (await file(page).boundingBox())!;
    await page.mouse.move(x + width / 2, y + height - 30);
    await page.mouse.click(x + width / 2, y + height - 30);
    await page.waitForTimeout(100);
    expect(await keyboard(page)).toBe('file');
  }).toPass();
}

/** Presses the link in the file until the app has asked about it. */
async function pressLink(page: Page) {
  await expect(async () => {
    if (await question(page).count()) return;
    await page
      .frameLocator('iframe[title="Preview of Report.docx"]')
      .frameLocator('iframe')
      .locator('file-link')
      .first()
      .click({ timeout: 2000 });
    await expect(question(page)).toBeVisible({ timeout: 1000 });
  }).toPass();
  // For some milliseconds a key still goes to what is under the question. No
  // reader is that fast.
  await page.waitForTimeout(300);
}

test('a reader who does not open a link goes on reading', async ({ page }) => {
  await open(page);
  for (let turn = 0; turn < 5; turn += 1) {
    await pressLink(page);
    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(question(page)).toHaveCount(0);
    await expect.poll(() => keyboard(page)).toBe('group');
  }
  await page.keyboard.press('Tab');
  await expect.poll(() => keyboard(page)).toBe('file');
  await page.keyboard.press('Shift+Tab');
  await expect.poll(() => keyboard(page)).not.toBe('file');
  await press(page);
  expect(await keyboard(page)).toBe('file');
});

for (const [what, width, left] of [
  ['leaves a panel beside the chat', 1400, 1],
  ['closes a panel over the chat', 390, 0],
] as const)
  test(`Escape after the question ${what}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await open(page);
    await pressLink(page);
    await page.keyboard.press('Escape');
    await expect(question(page)).toHaveCount(0);
    await expect.poll(() => keyboard(page)).toBe('group');
    await page.keyboard.press('Escape');
    await page.waitForTimeout(500);
    await expect(file(page)).toHaveCount(left);
  });
