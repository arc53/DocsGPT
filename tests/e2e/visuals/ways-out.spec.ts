// A visual must not be able to send anything out: not a request, not a bare
// connection, not a new tab. The listener is on this machine.

import type { Browser } from '@playwright/test';

import { App, expect, script, test } from './app';
import { Listener } from './listener';
import { waysOut, type WayOut } from './ways-out';

const AT_ONCE = 6;

/** The scripts of the frame, which a visual can copy. */
async function frameScripts(app: App) {
  const { outerScript, innerScript } = await app.page.evaluate(async () => {
    const url = document.querySelector('iframe')?.src ?? '';
    const page = await (await fetch(url)).text();
    const outer =
      new DOMParser().parseFromString(page, 'text/html').scripts[0]?.text ?? '';
    const [, inner = '""'] = /INNER_SCRIPT = (".*");/.exec(outer) ?? [];
    return { outerScript: outer, innerScript: JSON.parse(inner) as string };
  });
  expect(innerScript).toContain('createPolicy');
  return { outerScript, innerScript };
}

type Attempt = (listener: Listener) => WayOut;

/** Tries one way out. Returns what went wrong, or null. */
async function attempt(browser: Browser, way: Attempt, scripts: boolean) {
  const context = await browser.newContext();
  const listener = await Listener.start();
  const app = new App(await context.newPage());
  await app.open();
  await app.page.evaluate(() => {
    addEventListener('message', ({ data }) => {
      if (data === 'ALIVE') window.events.push(['alive']);
    });
    document.body.append(document.createElement('iframe')); // another frame of the app
  });
  const address = app.page.url();

  const { html, click } = way(listener);
  const filling = '<p style="height: 280px">x</p>';
  await app
    .show(script("top.postMessage('ALIVE', '*')") + filling + html, { scripts })
    .catch(() => undefined); // the checks below tell what happened
  if (click) {
    await app.page.mouse.move(400, 150);
    await app.page.waitForTimeout(150);
    await app.page.mouse.click(400, 150);
  }
  await app.page.waitForTimeout(1500);

  const problems: string[] = [...listener.heard];
  if (context.pages().length > 1) problems.push('another tab is open');
  if (app.page.url() !== address) problems.push('the app is gone');
  else {
    const events = await app.page.evaluate(() => window.events.flat());
    if (!events.includes(scripts ? 'alive' : 'ready'))
      problems.push(`the visual did not run: ${events.join()}`);
  }
  await context.close();
  listener.stop();
  return problems.length ? problems : null;
}

for (const scripts of [true, false])
  test(`nothing gets out, scripts ${scripts ? 'on' : 'off'}`, async ({
    app,
    browser,
  }) => {
    test.setTimeout(240_000);
    await app.show('<p>x</p>');
    const copied = await frameScripts(app);
    const all = (listener?: Listener) =>
      waysOut({
        port: listener?.port ?? 0,
        udpPort: listener?.udpPort ?? 0,
        ...copied,
      });

    const names = Object.keys(all());
    const got: Record<string, string[]> = {};
    const worker = async () => {
      for (let name = names.shift(); name; name = names.shift()) {
        const current = name;
        const problems = await attempt(
          browser,
          (listener) => all(listener)[current],
          scripts,
        );
        if (problems) got[current] = problems;
      }
    };
    await Promise.all(Array.from({ length: AT_ONCE }, worker));
    expect(got).toEqual({});
  });
