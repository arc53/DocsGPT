// What a file can open in the app: the question about a link.
// The whole app runs here, with one chat that is made up below.

import { expect, type Page, test } from '@playwright/test';

import { docx } from './files';
import { API_PORT, APP_URL } from './ports';

const WORD =
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
const FILE = { id: 'word', filename: 'Report.docx', version: 1 };
const TIME = '2027-01-01T00:00:00Z';
const ANSWERS: Record<string, unknown> = {
  '/api/config': { auth_type: null, requires_auth: false },
  '/api/get_conversations': [{ id: 'chat', name: 'A chat' }],
  '/api/get_single_conversation': {
    name: 'A chat',
    queries: [
      {
        prompt: 'Write a report',
        response: 'Here it is.',
        message_id: 'answer',
        status: 'complete',
        sources: [],
        tool_calls: [
          {
            tool_name: 'code_executor',
            action_name: 'run_code',
            call_id: 'call',
            arguments: {},
            status: 'completed',
            result: 'ok',
            artifacts: [{ ...FILE, title: FILE.filename }],
          },
        ],
        timestamp: TIME,
      },
    ],
  },
  '/api/artifacts/word': {
    success: true,
    artifact: {
      id: 'word',
      kind: 'file',
      title: FILE.filename,
      current_version: 1,
      spec: null,
      versions: [
        {
          version: 1,
          mime_type: WORD,
          filename: FILE.filename,
          size: 2000,
          sha256: null,
          preview_text: null,
          produced_by: { tool: 'code_executor' },
          created_at: TIME,
        },
      ],
    },
  },
};

/** Opens the file beside its chat. */
async function open(page: Page) {
  const headers = {
    'access-control-allow-origin': '*',
    'access-control-allow-headers': '*',
  };
  await page.route(`http://127.0.0.1:${API_PORT}/**`, (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === '/api/file-viewer') return route.continue();
    if (pathname === '/api/artifacts/word/download')
      return route.fulfill({
        headers,
        contentType: WORD,
        body: docx('Hello', { links: ['https://example.com/'] }),
      });
    const json = ANSWERS[pathname];
    return route.fulfill({
      status: json ? 200 : 404,
      headers,
      json: json ?? {},
    });
  });
  await page.goto(`${APP_URL}/c/chat`);
  await page.getByText(FILE.filename, { exact: true }).first().click();
  await expect(page.locator('[data-slot="file-bar"]')).toBeVisible({
    timeout: 30_000,
  });
}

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
