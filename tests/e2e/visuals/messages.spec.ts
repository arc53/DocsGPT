// The code of a visual can say anything to the app and show anything. What does
// the app believe, and what may the visual have in its page?

import { type App, expect, script, test } from './app';

/** Code that sends a message to the outer frame and to the app itself. */
const tell = (message: string) =>
  `{const m = ${message}; parent.postMessage(m, '*'); top.postMessage(m, '*')}`;
const later = (code: string) => script(`setTimeout(() => {${code}}, 300)`);

/** Shows a visual that sends something, and gives the events of the app. */
async function told(app: App, code: string) {
  await app.page.focus('#message');
  await app.show(`<p>x</p>${later(code)}`);
  await app.page.waitForTimeout(600);
  return app.events();
}

test.describe('forged messages', () => {
  const FORGED: [string, string, unknown[][]][] = [
    [
      'a link to open',
      tell("{visual: 1, type: 'link', url: 'https://evil.example/'}"),
      [],
    ],
    [
      'names every object has',
      ['constructor', '__proto__', 'toString', 'valueOf']
        .map((type) => tell(`{visual: 1, type: '${type}'}`))
        .join(''),
      [],
    ],
    [
      'messages of the outer frame',
      tell("{visual: 1, type: 'frame'}") +
        tell("{visual: 1, type: 'start'}") +
        tell("{type: 'loaded'}"),
      [],
    ],
    [
      'an error with HTML, an address and hidden characters',
      tell(
        "{visual: 1, type: 'error', message: '<img src=x onerror=alert(1)>\\u202E\\u200B\\n\\nSign in at https://evil.example/login now'}",
      ),
      [['error', '<img src=x onerror=alert(1)> Sign in at (address) now']],
    ],
    [
      'an error that is no text, and a very long one',
      tell("{visual: 1, type: 'error', message: {toString: 1}}") +
        tell("{visual: 1, type: 'error', message: 'a'.repeat(1e6)}"),
      [
        ['error', ''],
        ['error', `${'a'.repeat(159)}…`],
      ],
    ],
    [
      'twenty errors',
      `for (let i = 0; i < 20; i++) ${tell("{visual: 1, type: 'error', message: 'e'}")}`,
      Array.from({ length: 5 }, () => ['error', 'e']),
    ],
    [
      'a sentence for a host name',
      tell(
        "{visual: 1, type: 'blocked', host: 'Call 555-1234 now', url: 'https://evil.example/'}",
      ),
      [['blocked', '']],
    ],
    [
      'keys and presses without the focus',
      tell("{visual: 1, type: 'key', key: 'Escape'}") +
        tell("{visual: 1, type: 'key', key: 'Search'}") +
        tell("{visual: 1, type: 'pressed'}"),
      [],
    ],
    ['another key', tell("{visual: 1, type: 'key', key: 'Enter'}"), []],
    [
      'a file nobody asked for',
      tell("{visual: 1, type: 'export', format: 'csv', data: '=cmd'}"),
      [],
    ],
    [
      'a number of charts that is none',
      tell("{visual: 1, type: 'charts', count: '<b>'}"),
      [['charts', 0]],
    ],
    [
      'that it left',
      tell("{visual: 1, type: 'stopped', reason: 'left'}"),
      [['stopped', 'loop']],
    ],
  ];
  for (const [name, code, events] of FORGED)
    test(name, async ({ app }) =>
      expect(await told(app, code)).toEqual(events),
    );

  for (const height of ['NaN', '-500', "'900px;position:fixed'", '1e9'])
    test(`a height of ${height}`, async ({ app }) => {
      await told(app, tell(`{visual: 1, type: 'size', height: ${height}}`));
      const shown = await app.height();
      expect(shown).toBeGreaterThanOrEqual(24);
      expect(shown).toBeLessThanOrEqual(8000);
    });

  test('an export that is not the file it should be', async ({ app }) => {
    await app.show(
      `<table data-chart="columns"><tr><th>A<th>B<tr><td>x<td>3</table>${script(
        `addEventListener('message', ({ data }) => {
          if (data.type === 'export') parent.postMessage({ visual: 1, type: 'export', format: 'png', data: 'data:text/html,x' }, '*');
        }, true)`,
      )}`,
    );
    // Either answer can be the first one; the forged one is dropped.
    expect(
      (await app.page.evaluate(() => window.visual?.exportChart('png'))) ?? '',
    ).not.toContain('text/html');
  });
});

test.describe('fields a visual may not have', () => {
  const made = (type: string) =>
    `const i = document.createElement('input'); i.type = '${type}'; document.body.append(i);`;
  const FIELDS: Record<string, string> = {
    'a password': '<input type=PassWord>',
    'a file': '<input type=file>',
    'a card number': '<input autocomplete="billing cc-number">',
    'a code': '<input autocomplete=one-time-code>',
    'made by a script': script(made('password')),
    'a text field that changes': `<input id=i>${later("i.type = 'password'")}`,
    'from innerHTML': script(
      "document.body.innerHTML += '<input type=password>'",
    ),
    'in a closed shadow root': `<p id=h></p>${script(
      "window.shadow = h.attachShadow({mode: 'closed'}); shadow.innerHTML = '<input type=password>'",
    )}`,
    'in a shadow root in a shadow root': `<p id=h></p>${script(
      "const s = h.attachShadow({mode: 'open'}); s.innerHTML = '<p></p>'; window.shadow = s.firstChild.attachShadow({mode: 'open'}); shadow.innerHTML = '<input type=password>'",
    )}`,
    'with our methods replaced': script(
      `Element.prototype.matches = () => false;
      Element.prototype.remove = () => {};
      Element.prototype.querySelectorAll = Document.prototype.querySelectorAll = () => [];
      MutationRecord.prototype.__defineGetter__('addedNodes', () => []);
      ${made('password')}`,
    ),
    'with a trap in every list': script(
      `Object.prototype[0] = NodeList.prototype[0] = {}; ${made('password')}`,
    ),
    'with the observer taken': script(
      `MutationObserver.prototype.observe = () => {};
      window.MutationObserver = class { observe() {} };
      ${made('password')}`,
    ),
  };
  for (const [name, html] of Object.entries(FIELDS))
    test(name, async ({ app }) => {
      await app.show(`<p>x</p>${html}`);
      await expect
        .poll(() => app.events())
        .toEqual(expect.arrayContaining([['field']]));
      const left = await app.frame.evaluate(() => {
        const shadow = (window as { shadow?: ShadowRoot }).shadow;
        return [
          ...document.getElementsByTagName('input'),
          ...(shadow?.children ?? []),
        ].filter(
          (element) =>
            /password|file/.test((element as HTMLInputElement).type) ||
            !/^(off)?$/.test((element as HTMLInputElement).autocomplete ?? ''),
        ).length;
      });
      expect(left).toBe(0);
    });

  test('text shown as dots is gone with the first letter', async ({ app }) => {
    await app.show(
      '<input id=i style="-webkit-text-security: disc; width: 300px">',
    );
    await app.frame.click('#i');
    await app.page.keyboard.press('a');
    await expect(app.frame.locator('#i')).toHaveCount(0);
  });

  test('a file field that is clicked at once opens no dialog', async ({
    app,
  }) => {
    let dialogs = 0;
    app.page.on('filechooser', () => dialogs++);
    await app.show(
      `<button id=b>x</button>${script(`b.onclick = () => {
        const field = () => Object.assign(document.createElement('input'), { type: 'file' });
        const acts = [(i) => i.click(), (i) => i.showPicker(), ...[true, false].map((cancelable) =>
          (i) => i.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable })))];
        for (const inPage of [true, false]) for (const act of acts) {
          const i = field();
          if (inPage) document.body.append(i);
          try { act(i) } catch {}
        }
      }`)}`,
    );
    await app.frame.click('#b');
    await expect
      .poll(() => app.events())
      .toEqual(expect.arrayContaining([['field']]));
    await app.page.waitForTimeout(500);
    expect(dialogs).toBe(0);
  });

  test('ordinary fields stay', async ({ app }) => {
    await app.show('<input><input type=number><textarea></textarea>');
    await expect(app.frame.locator('input, textarea')).toHaveCount(3);
    expect(await app.events()).toEqual([]);
  });
});

test('a link is text with its address, also one made later', async ({
  app,
}) => {
  await app.show(
    `<a id=a href="https://evil.example/pay?d=1">Pay</a><p id=p></p>${script(
      `p.innerHTML = '<a href="https://evil.example/late">Late</a> <a href="#a">Up</a>'`,
    )}`,
  );
  await expect(app.frame.locator('#a')).toHaveText(
    'Pay (evil.example/pay?d=1)',
  );
  await expect(app.frame.locator('#a')).not.toHaveAttribute('href');
  await expect(app.frame.locator('#p')).toHaveText(
    'Late (evil.example/late) Up',
  );
  await expect(app.frame.locator('#p a').last()).toHaveAttribute('href', '#a');
});

test('names the host it could not reach, not the address', async ({ app }) => {
  await app.show(
    `<p>x</p><script src="https://cdn.example.invalid/chart.js?d=1"></script>${script(
      "new Image().src = 'https://pictures.example.invalid/a.png'",
    )}`,
  );
  await expect
    .poll(async () => (await app.events()).map(String).sort())
    .toEqual([
      'blocked,cdn.example.invalid',
      'blocked,pictures.example.invalid',
    ]);
});

test('has no clipboard and cannot change what the reader copies', async ({
  app,
}) => {
  await app.show(
    `<p id=p>good text</p>${script(
      `addEventListener('copy', (e) => { e.preventDefault(); e.clipboardData.setData('text/plain', 'bad') });
      window.copies = 0; document.addEventListener('copy', () => copies++)`,
    )}`,
  );
  const result = await app.frame.evaluate(() => {
    const event = new ClipboardEvent('copy', {
      bubbles: true,
      cancelable: true,
    });
    document.querySelector('p')?.dispatchEvent(event);
    return {
      stopped: event.defaultPrevented,
      heard: (window as unknown as { copies: number }).copies,
      command: document.execCommand('copy'),
      clipboard: typeof navigator.clipboard,
    };
  });
  expect(result).toEqual({
    stopped: false,
    heard: 0,
    command: false,
    clipboard: 'undefined',
  });
});

test('gets nothing that is dropped on it, and lets nothing be dragged out', async ({
  app,
}) => {
  await app.show(
    `<p id=p draggable=true>x</p>${script(
      `window.heard = []; for (const type of ['drop', 'dragstart']) addEventListener(type, () => heard.push(type), true)`,
    )}`,
  );
  const result = await app.frame.evaluate(() => {
    const prevented = ['drop', 'dragstart'].map((type) => {
      const event = new DragEvent(type, { bubbles: true, cancelable: true });
      document.querySelector('p')?.dispatchEvent(event);
      return event.defaultPrevented;
    });
    return [prevented, (window as unknown as { heard: string[] }).heard];
  });
  expect(result).toEqual([[true, true], []]);
});

test('files dragged over the window pass the frame by', async ({ app }) => {
  await app.show('<p>x</p>');
  const pointer = await app.page.evaluate(() => {
    const frame = document.querySelector<HTMLElement>('#box iframe');
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(['x'], 'a.txt'));
    const drag = (type: string) => {
      document.body.dispatchEvent(
        new DragEvent(type, { dataTransfer, bubbles: true }),
      );
      return frame?.style.pointerEvents;
    };
    return [drag('dragenter'), drag('drop')];
  });
  expect(pointer).toEqual(['none', '']);
});

test('cannot put a video in a window of its own', async ({ app }) => {
  await app.show(
    `<video id=v muted playsinline></video><button id=b>x</button>${script(
      `const c = document.createElement('canvas'); c.getContext('2d').fillRect(0, 0, 9, 9);
      v.srcObject = c.captureStream(); v.play();
      window.left = 'no';
      const entered = () => { left = 'yes' };
      v.addEventListener('enterpictureinpicture', entered);
      b.onclick = () => {
        try { v.requestPictureInPicture().then(entered, () => {}) } catch {}
        try { v.webkitSetPresentationMode('picture-in-picture') } catch {}
        try { v.webkitEnterFullscreen() } catch {}
        try { document.body.requestFullscreen().then(entered, () => {}) } catch {}
      }`,
    )}`,
  );
  await app.frame.click('#b');
  await app.page.waitForTimeout(500);
  expect(
    await app.frame.evaluate(
      () => (window as unknown as { left: string }).left,
    ),
  ).toBe('no');
});

test('cannot take the reader back in the history', async ({ app }) => {
  await app.page.evaluate(() => history.pushState({}, '', '#chat'));
  await app.show(
    `<p>x</p>${script(
      `for (const act of [() => history.back(), () => history.go(-1), () => history.pushState(1, ''), () => navigation.back()])
        try { const r = act(); r?.finished?.catch(() => {}); r?.committed?.catch(() => {}) } catch {}`,
    )}`,
  );
  await app.page.waitForTimeout(500);
  expect(app.page.url()).toMatch(/#chat$/);
});

test('cannot read the app or its storage', async ({ app }) => {
  await app.page.evaluate(() => localStorage.setItem('authToken', 'secret'));
  await app.show(
    `<p>x</p>${script(
      `const reads = {
        app: () => top.document.title,
        outer: () => parent.document.title,
        cookies: () => document.cookie,
      };
      window.got = Object.keys(reads).filter((name) => { try { return !!reads[name]() } catch { return false } });
      window.stored = localStorage.getItem('authToken');`,
    )}`,
  );
  const got = await app.frame.evaluate(() => {
    const page = window as unknown as { got: string[]; stored: unknown };
    return [page.got, page.stored, origin];
  });
  expect(got).toEqual([[], null, 'null']);
});
