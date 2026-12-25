/**
 * A visual in an answer, from the model's call to the chat that is opened again.
 *
 * The page is kept once, beside the message, and the chat loads it by its id.
 * So the whole way is tested here: the call, the page's row, the frame it runs
 * in, the large view, and a second visit.
 */

import * as playwright from '@playwright/test';
const { expect, test } = playwright;

import type { Page } from '@playwright/test';

import { newUserContext } from '../../helpers/auth.js';
import { pg } from '../../helpers/db.js';
import { resetDb } from '../../helpers/reset.js';

const HTML = `<label>Days late <output>7</output><input id="days" type="range" min="0" max="30" value="7"></label>
<div class="stat"><span>Fee</span><b id="fee">€420</b></div>
<script>
const days = document.getElementById('days');
days.oninput = () => {
  days.previousElementSibling.value = days.value;
  document.getElementById('fee').textContent = '€' + days.value * 60;
};
</script>`;

/** A reply that shows the page above and then writes a sentence. */
function visualPlan(): string {
  const plan = {
    tool: { action: 'show_visual', args: { title: 'Late fee', html: HTML } },
    answer: 'Each day costs 60 euros.',
  };
  const encoded = Buffer.from(JSON.stringify(plan)).toString('base64url');
  return `[[MOCK_LLM_PLAN:${encoded}]]`;
}

/** The model's page: it runs in a frame inside the visual's frame. */
const drawnPage = (page: Page) =>
  page.frameLocator('[data-visual] iframe').frameLocator('iframe');

test('a visual is drawn, keeps its state in the large view, and is there again after a reload', async ({
  browser,
}) => {
  await resetDb();
  const { context, sub } = await newUserContext(browser);
  try {
    const page = await context.newPage();
    await page.goto('/');
    const input = page.locator('#message-input');
    await expect(input).toBeVisible();
    await input.fill(`What does being late cost? ${visualPlan()}`);
    await input.press('Enter');

    const chat = page.getByRole('region', { name: 'Messages' });
    await expect(chat.getByText('Each day costs 60 euros.')).toBeVisible();
    await expect(page.locator('[data-visual] iframe')).toBeVisible();
    await expect(drawnPage(page).locator('#fee')).toHaveText('€420');
    await drawnPage(page).locator('#days').fill('12');
    await expect(drawnPage(page).locator('#fee')).toHaveText('€720');

    const large = page.getByRole('dialog', { name: 'Late fee' });
    await page.locator('[data-visual]').hover();
    await page.getByRole('button', { name: 'Expand' }).click();
    await expect(large).toBeVisible();
    await expect(drawnPage(page).locator('#fee')).toHaveText('€720');
    await page.keyboard.press('Escape');
    await expect(large).toBeHidden();
    await expect(page.locator('[data-visual] iframe')).toBeVisible();

    // The page is in one row, and the message only points to it.
    const { rows } = await pg.query<{ id: string; title: string }>(
      `SELECT id, title FROM artifacts WHERE user_id = $1 AND kind = 'visual'`,
      [sub],
    );
    expect(rows).toHaveLength(1);
    const { rows: saved } = await pg.query<{ tool_calls: unknown }>(
      `SELECT tool_calls FROM conversation_messages WHERE user_id = $1`,
      [sub],
    );
    expect(JSON.stringify(saved)).toContain(rows[0].id);
    expect(JSON.stringify(saved)).not.toContain('<script>');

    await page.reload();
    await expect(drawnPage(page).locator('#fee')).toHaveText('€420');
  } finally {
    await context.close();
  }
});
