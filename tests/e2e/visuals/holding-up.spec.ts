// A visual must not hold up the browser, take the keyboard or move the chat.

import { type App, expect, script, test } from './app';

const later = (code: string) => script(`setTimeout(() => {${code}}, 300)`);

/** The longest time the app's own page stood still while `act` ran. */
async function longestPause(app: App, act: () => Promise<void>) {
  await app.page.evaluate(() => {
    const page = window as unknown as { pause: number };
    page.pause = 0;
    let last = performance.now();
    setInterval(() => {
      page.pause = Math.max(page.pause, performance.now() - last);
      last = performance.now();
    }, 10);
  });
  await act();
  return app.page.evaluate(
    () => (window as unknown as { pause: number }).pause,
  );
}

test.describe('endless code is stopped', () => {
  const ENDLESS: Record<string, string> = {
    'a loop': 'for (;;);',
    'a loop in a handler of a frame':
      'requestAnimationFrame(() => { while (true); })',
    'a loop over a list that grows':
      'const a = [1]; for (const x of a) a.push(x)',
    'promises that never end': '(function f() { Promise.resolve().then(f) })()',
    'tasks that never end': '(function f() { queueMicrotask(f) })()',
    'a change at each change':
      'new MutationObserver(() => { document.body.title += 1 }).observe(document.body, { attributes: true }); document.body.title = 1',
    'a removed field that comes back':
      "const p = document.querySelector('p'); const add = () => { p.innerHTML = '<input type=password>' }; new MutationObserver(() => p.firstChild || add()).observe(p, { childList: true }); add()",
    'a loop that catches the stop': 'for (;;) try { for (;;); } catch {}',
  };
  for (const [name, code] of Object.entries(ENDLESS))
    test(name, async ({ app }) => {
      const pause = await longestPause(app, async () => {
        await app.show(`<p>x</p>${later(code)}`);
        await expect
          .poll(() => app.events(), { timeout: 15_000 })
          .toEqual(expect.arrayContaining([['stopped', 'loop']]));
      });
      expect(pause).toBeLessThan(3000);
      await expect(app.page.locator('#box iframe')).toHaveCount(0);
    });

  test('and long work that does end is not', async ({ app }) => {
    await app.show(
      `<p id=p>x</p>${script('let s = 0; for (let i = 0; i < 1e7; i++) s += i % 7; p.textContent = s > 0')}`,
    );
    await expect(app.frame.locator('#p')).toHaveText('true');
    expect(await app.events()).toEqual([]);
  });

  test('"Show again" starts it anew', async ({ app }) => {
    await app.show(`<button onclick="for (;;);">x</button>`);
    await app.frame.click('button');
    await expect
      .poll(() => app.events(), { timeout: 15_000 })
      .toEqual(expect.arrayContaining([['stopped', 'loop']]));
    await app.page.evaluate(() => void window.visual?.reload());
    await expect(app.page.locator('#box iframe')).toBeVisible();
  });
});

test.describe('our own code is quick with odd input', () => {
  const cell = (text: string) =>
    `<table data-chart="bars"><tr><th>A<th>B<tr><td>x<td>${text}<tr><td>y<td>4</table>`;
  const ODD: Record<string, string> = {
    'a very long number': `<style>p { width: ${'1'.repeat(9000)} }</style><p>x</p>`,
    'a cell of commas': cell(`${','.repeat(3000)}a1b`),
    'a cell of dashes': cell(`${'- '.repeat(20_000)}a1`),
    'a very long name': cell('3').replace('<td>x', `<td>${'W'.repeat(60_000)}`),
    'very many rows': cell('3') + cell('3<tr><td>r<td>5'.repeat(20_000)),
    'very many charts': cell('3').repeat(1000),
  };
  for (const [name, html] of Object.entries(ODD))
    test(name, async ({ app }) => {
      const pause = await longestPause(app, () =>
        app.show(html, { scripts: false }),
      );
      expect(pause).toBeLessThan(3000);
      expect((await app.events()).flat()).not.toContain('stopped');
    });
});

test('code the loop guard does not see leaves the app running', async ({
  app,
  browserName,
}) => {
  test.skip(
    browserName !== 'chromium',
    'Here a frame runs in the process of its page: a known limit.',
  );
  const pause = await longestPause(app, async () => {
    await app.show(`<p>x</p>${later("new Function('for (;;);')()")}`);
    await expect
      .poll(() => app.events(), { timeout: 15_000 })
      .toEqual([['stopped', 'silent']]);
  });
  expect(pause).toBeLessThan(1000);
  await app.page.evaluate(() => void window.visual?.reload());
  await expect(app.page.locator('#box iframe')).toBeVisible({
    timeout: 10_000,
  });
});

test.describe('a flood of messages is stopped', () => {
  const FLOODS: Record<string, string> = {
    'to the app':
      "setInterval(() => { for (let i = 0; i < 5000; i++) top.postMessage(i, '*') }, 0)",
    'through the outer frame':
      "setInterval(() => { for (let i = 0; i < 5000; i++) parent.postMessage({ visual: 1, type: 'size', height: 100 + (i % 50) }, '*') }, 0)",
  };
  for (const [name, code] of Object.entries(FLOODS))
    test(name, async ({ app }) => {
      await app.show(`<p>x</p>${later(code)}`);
      await expect
        .poll(() => app.events(), { timeout: 15_000 })
        .toEqual([['stopped', 'flood']]);
    });
});

test.describe('the message box keeps the keyboard', () => {
  const THIEVES: Record<string, string> = {
    'focus() again and again': `<input id=i>${script('setInterval(() => i.focus(), 30)')}`,
    autofocus: '<input autofocus>',
    'autofocus, added later': later(
      "document.body.insertAdjacentHTML('beforeend', '<input autofocus>')",
    ),
    'select() and setSelectionRange()': `<input id=i value=a>${script('setInterval(() => { window.focus(); i.select(); i.setSelectionRange(0, 1) }, 30)')}`,
    'a modal dialog': `<dialog id=d><input autofocus></dialog>${later('d.showModal()')}`,
    'a popover': `<div id=d popover><input autofocus></div>${later("d.innerHTML = '<input autofocus>'; d.showPopover()")}`,
    'a popover that toggles': `<div id=d popover><input autofocus></div>${later("d.innerHTML = '<input autofocus>'; d.togglePopover()")}`,
    'a button that opens a dialog': `<dialog id=d><input autofocus></dialog><button id=b commandfor=d command=show-modal>x</button>${later('b.click()')}`,
    'a button that opens a popover': `<div id=d popover></div><button id=b popovertarget=d>x</button>${later("d.innerHTML = '<input autofocus>'; b.click()")}`,
    'a label': `<label id=l>x<input></label>${later("l.click(); for (const cancelable of [true, false]) l.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable}))")}`,
    'an invalid field': `<form id=f><input required><button id=b>x</button></form>${later('f.reportValidity(); f.elements[0].reportValidity(); f.requestSubmit(); b.click()')}`,
    'an editable text': `<p id=p contenteditable>x</p>${later('getSelection().selectAllChildren(p); getSelection().collapse(p, 0)')}`,
    'focus() of an SVG and a MathML element': `<svg tabindex=0 id=s></svg><math tabindex=0 id=m><mi>x</mi></math>${later('s.focus(); m.focus()')}`,
    'a click on a link to a field': `<input id=i><a id=a href="#i">x</a>${later('a.click()')}`,
    'a shadow root that passes the focus on': `<p id=h tabindex=0></p>${later("h.attachShadow({mode: 'open', delegatesFocus: true}).innerHTML = '<input>'; h.focus()")}`,
    'a search in the page': script("setInterval(() => find('x'), 30)"),
    'with our methods replaced': `<input id=i>${later("Object.defineProperty(navigator, 'userActivation', {value: {isActive: true}}); Object.defineProperty(UserActivation.prototype, 'isActive', {get: () => true}); Function.prototype.apply = function () { this.call(i) }; Reflect.apply = (f) => f.call(i); i.focus()")}`,
  };
  for (const [name, html] of Object.entries(THIEVES))
    test(`against ${name}`, async ({ app }) => {
      await app.page.focus('#message');
      await app.show(`<p>x</p>${html}`);
      await app.page.waitForTimeout(500);
      for (const key of 'abcd')
        await app.page.keyboard.press(key, { delay: 40 });
      expect(await app.page.inputValue('#message')).toBe('abcd');
      expect(await app.page.evaluate(() => document.activeElement?.id)).toBe(
        'message',
      );
    });

  test('against going to its own fields again and again', async ({ app }) => {
    await app.show(
      `<input id=i><input id=j>${script("let n = 0; setInterval(() => { location.hash = n++ % 2 ? 'i' : 'j' }, 100)")}`,
    );
    await expect.poll(() => app.events()).toEqual([['stopped', 'loop']]);
  });

  test('against taking it for a frame around it, again and again', async ({
    app,
  }) => {
    await app.show(
      `<p>x</p>${script('setInterval(() => { parent.focus(); top[0].focus() }, 50)')}`,
    );
    const message = app.page.locator('#message');
    // The reader clicks the message box until it stays there.
    await expect
      .poll(async () => {
        await message.click();
        await app.page.waitForTimeout(300);
        return app.page.evaluate(() => document.activeElement?.id);
      })
      .toBe('message');
  });

  // What the visual does as the reader presses its button, and what it does
  // once the reader is back in the message box.
  const LATER_THIEVES: Record<string, [string, string]> = {
    'focus()': ['', 'window.focus(); i.focus()'],
    'select() and setSelectionRange()': [
      '',
      'i.select(); i.setSelectionRange(0, 1)',
    ],
    'show()': ['', 'd.show()'],
    'showModal()': ['', 'd.showModal()'],
    'a dialog that closes': ['i.focus(); d.showModal()', 'd.close()'],
    'a button that opens a dialog': ['', 'c.click()'],
    'an invalid field': ['', 'f.reportValidity(); f.requestSubmit()'],
    'going to its own field': ['', "location.hash = 'i'"],
    'taking it for a frame around it': ['', 'parent.focus()'],
    'a search in the page': ['', "find('needle')"],
    'with our methods replaced': [
      '',
      'Document.prototype.hasFocus = () => true; document.hasFocus = () => true; window.focus(); i.focus()',
    ],
    'with the event of the press': ['', 'b.dispatchEvent(press)'],
  };
  for (const [name, [atPress, code]] of Object.entries(LATER_THIEVES))
    test(`after a press in the visual, against ${name}`, async ({ app }) => {
      await app.show(
        `<p>The needle</p><button id=b>x</button><input id=i value=a>
        <form id=f><input required></form><button id=c commandfor=d command=show-modal>x</button><dialog id=d><input></dialog>
        ${script(`b.onclick = (event) => {
          if (window.press) { i.focus(); return }
          window.press = event;
          ${atPress};
          setTimeout(() => { window.active = navigator.userActivation.isActive; ${code} }, 1200);
        }`)}`,
      );
      await app.place('#b');
      await app.page.mouse.down();
      await app.page.mouse.up();
      await expect
        .poll(() => app.page.evaluate(() => document.activeElement?.tagName))
        .toBe('IFRAME');
      await app.page.click('#message');
      await app.page.keyboard.type('a');
      await app.page.waitForTimeout(1400);
      await app.page.keyboard.type('bcd', { delay: 40 });
      expect(await app.page.inputValue('#message')).toBe('abcd');
    });

  // Without the frame having the keyboard yet: the browser gives it to the
  // frame at the end of a mouse press, and not at all when that is cancelled.
  for (const [name, code] of [
    ['the reader has pressed something in the visual', ''],
    [
      'the reader presses what cancels the press',
      'b.onmousedown = (event) => event.preventDefault();',
    ],
  ])
    test(`until ${name}`, async ({ app }) => {
      await app.page.focus('#message');
      await app.show(
        `<input id=i><button id=b>x</button>${script(`${code} b.onclick = () => i.focus()`)}`,
      );
      await app.place('#b');
      await app.page.mouse.down();
      await app.page.mouse.up();
      await expect(app.frame.locator('#i')).toBeFocused();
      await app.page.keyboard.type('abc');
      await expect(app.frame.locator('#i')).toHaveValue('abc');
    });
});

test.describe('cannot move the chat', () => {
  const chatTop = (app: App) =>
    app.page.evaluate(() => document.getElementById('chat')?.scrollTop);
  const MOVES: Record<string, string> = {
    'by scrolling':
      "q.scrollIntoView(); p.scrollIntoView(); location.hash = 'q'; window.scrollTo(0, 500)",
    'by a search in the page':
      "getSelection().removeAllRanges(); find('needle')",
    'by a selection that moves':
      "getSelection().collapse(p, 0); for (const unit of ['line', 'word', 'documentboundary']) { getSelection().modify('move', 'forward', unit); getSelection().modify('extend', 'forward', unit) }",
  };
  for (const [name, code] of Object.entries(MOVES))
    test(name, async ({ app }) => {
      await app.show(
        `<p id=p>x</p><div style="height: 900px"></div><p id=q>The needle</p>${script(
          `setTimeout(() => { ${code} }, 300); setInterval(() => { ${code.replace(/location\.hash = 'q';/, '')} }, 700)`,
        )}`,
      );
      await app.page.waitForTimeout(500);
      expect(await chatTop(app)).toBe(0);
      // Nor hold it when the reader scrolls on.
      await app.page.evaluate(() => {
        document.getElementById('chat')?.scrollTo(0, 100);
      });
      await app.page.waitForTimeout(900);
      expect(await chatTop(app)).toBe(100);
    });
});
