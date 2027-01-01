// What a visual can open in the app: the search, with the shortcut for it. The
// whole app runs here, with one chat that is made up below.

import { expect, type Page, test } from '@playwright/test';

import { API_PORT, APP_URL } from './ports';

const TIME = '2027-01-01T00:00:00Z';
const answers = (html: string): Record<string, unknown> => ({
  '/api/config': { auth_type: null, requires_auth: false },
  '/api/get_conversations': [{ id: 'chat', name: 'A chat' }],
  '/api/get_single_conversation': {
    name: 'A chat',
    queries: [
      {
        prompt: 'Show the late fees',
        response: 'Here they are.',
        message_id: 'answer',
        status: 'complete',
        sources: [],
        tool_calls: [
          {
            tool_name: 'show_visual',
            action_name: 'show_visual',
            call_id: 'call',
            arguments: { title: 'Late fees' },
            status: 'completed',
            visual: { id: 'visual', title: 'Late fees' },
          },
        ],
        timestamp: TIME,
      },
    ],
  },
  '/api/visuals/visual': {
    success: true,
    visual: {
      id: 'visual',
      title: 'Late fees',
      mode: 'on',
      html,
      blocks: [{ kind: 'text', text: 'Late fees' }],
    },
  },
});

/** Opens the chat and waits until its visual is drawn. */
async function open(page: Page, html: string) {
  const known = answers(html);
  await page.route(`http://127.0.0.1:${API_PORT}/**`, (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === '/api/visual') return route.continue();
    const json = known[pathname];
    return route.fulfill({
      status: json ? 200 : 404,
      headers: {
        'access-control-allow-origin': '*',
        'access-control-allow-headers': '*',
      },
      json: json ?? {},
    });
  });
  await page.goto(`${APP_URL}/c/chat`);
  await expect(visual(page)).toBeVisible({ timeout: 30_000 });
}

const visual = (page: Page) => page.locator('[data-visual] iframe');
const insideOf = (page: Page) =>
  page.frames().find((frame) => frame.parentFrame()?.parentFrame());
const search = (page: Page) => page.getByPlaceholder(/search/i);
const keyboardIsInVisual = (page: Page) =>
  page.evaluate(() => document.activeElement?.tagName === 'IFRAME');

/**
 * Presses in the visual. A frame that was just shown gets no press before it is
 * painted: the page below gets it, and the keys after it.
 */
async function press(page: Page) {
  await expect(async () => {
    const { x, y, width, height } = (await visual(page).boundingBox())!;
    const top = Math.max(y, 100);
    const bottom = Math.min(y + height, 600);
    await page.mouse.click(x + width / 2, (top + bottom) / 2);
    await page.waitForTimeout(100);
    expect(await insideOf(page)!.evaluate(() => document.hasFocus())).toBe(
      true,
    );
  }).toPass();
}

/** Whether the search stays closed after one Escape. */
async function escape(page: Page) {
  await page.keyboard.press('Escape');
  await page.waitForTimeout(300);
  for (let look = 0; look < 15; look += 1) {
    if (await search(page).count()) return false;
    await page.waitForTimeout(100);
  }
  return true;
}

test('the shortcut opens the search from a visual, and the reader goes on', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1400, height: 800 }); // the search is no sheet
  await open(
    page,
    '<p style="height: 200px">Late fees</p><input type="number" aria-label="Days late">',
  );
  const place = page.getByRole('group', { name: 'Late fees' });
  for (let turn = 0; turn < 4; turn += 1) {
    if (turn < 2) await press(page);
    else {
      // Back through More and Expand. Some browsers skip buttons on Tab.
      for (let step = 0; step < 3; step += 1) {
        await page.keyboard.press('Tab');
        if (await keyboardIsInVisual(page)) break;
      }
      expect(await keyboardIsInVisual(page)).toBe(true);
    }
    await page.keyboard.press('ControlOrMeta+k');
    await expect(search(page)).toBeFocused();
    expect(await escape(page)).toBe(true);
    await expect(place).toBeFocused();
  }
  await press(page);
  expect(await keyboardIsInVisual(page)).toBe(true);
});

test('the chat stays where it is when the search closes', async ({ page }) => {
  await page.setViewportSize({ width: 1400, height: 800 });
  await open(page, '<p style="height: 2000px">Late fees</p>');
  await page.getByText('Show the late fees').first().scrollIntoViewIfNeeded();
  const place = async () => (await visual(page).boundingBox())!.y;
  const before = await place();
  expect(before).toBeGreaterThan(50); // its end is below the window
  await press(page);
  await page.keyboard.press('ControlOrMeta+k');
  await expect(search(page)).toBeFocused();
  expect(await escape(page)).toBe(true);
  expect(await place()).toBe(before);
});
