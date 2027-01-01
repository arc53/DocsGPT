// Who has the keyboard: the reader gets into a file and out again as they
// like.

import { expect, test } from './app';
import { pdf } from './files';

test.describe('by finger', () => {
  test.use({ hasTouch: true });

  test('the reader gets into the file', async ({ app, browserName }) => {
    test.skip(browserName === 'webkit', 'Here a made-up finger moves no focus');
    await app.show('pdf', pdf([{ text: ['Hello'] }]));
    await app.page.touchscreen.tap(50, 10);
    await app.page.keyboard.type('x');
    // Try immediately. A browser that gives the app no sign of the tap may
    // still keep the keyboard with the message until the next tap.
    await expect(async () => {
      await app.page.touchscreen.tap(500, 380);
      await app.page.waitForTimeout(300);
      expect(await app.hasMessageFocus()).toBe(false);
    }).toPass();
    expect(await app.said()).toContainEqual({ type: 'pressed' });
  });
});

test('the reader gets into the file by the Tab key, and as a screen reader does', async ({
  app,
}) => {
  await app.show('pdf', pdf([{ text: ['Hello'] }]));
  const isInFile = () =>
    app.page.evaluate(() => document.activeElement?.localName === 'iframe');
  const message = app.page.locator('#message');
  await message.focus();
  await app.page.keyboard.type('x');
  await app.page.keyboard.press('Tab');
  await app.page.waitForTimeout(300);
  expect(await isInFile()).toBe(true);

  // It moves the focus without a key or a press that the app could see.
  await message.focus();
  await app.page.waitForTimeout(1200);
  await app.page.evaluate(() => document.querySelector('iframe')?.focus());
  await app.page.waitForTimeout(300);
  expect(await isInFile()).toBe(true);
});
