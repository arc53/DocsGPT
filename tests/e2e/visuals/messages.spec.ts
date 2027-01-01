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

  /** What is on the page after "x", without scripts. */
  const rest = (app: App) =>
    app.frame.evaluate(() => {
      const copy = document.body.cloneNode(true) as HTMLElement;
      copy.querySelectorAll('script').forEach((element) => element.remove());
      return copy.innerHTML.replace(/\s+/g, ' ').trim().replace('<p>x</p>', '');
    });
  const PASSWORD = '<label>Your password <input type=password></label>';
  // Each is a page, and what is left of it.
  const LABELS: Record<string, [string, string]> = {
    'around it': [PASSWORD, ''],
    'around it, with a hint': [
      '<label><b>File</b><br><input type=file><small>PDF or Word</small></label>',
      '',
    ],
    'that names it': [
      '<label for=c>Card</label><i>or</i><input id=c autocomplete=cc-number>',
      '<i>or</i>',
    ],
    'just before it': ['<label>Password</label> <input type=password>', ''],
    'in wrappers of their own': [
      '<div class="grid"><div><label for=p>Password</label><p><input id=p type=password><br></p></div><div>Fee</div></div>',
      '<div class="grid"><div>Fee</div></div>',
    ],
    'of two fields': [
      '<label>Card <input autocomplete=cc-number><input autocomplete=cc-csc></label>',
      '',
    ],
    'made by a script': [
      script(`document.body.insertAdjacentHTML('beforeend', '${PASSWORD}')`),
      '',
    ],
  };
  const NOT_ONLY_ITS_LABEL: Record<string, [string, string]> = {
    'has another field': [
      '<label>Name <input type=password><select></select></label>',
      '<label>Name <select autocomplete="off"></select></label>',
    ],
    'has a value': [
      '<label>Fee <output>7</output><input type=password></label>',
      '<label>Fee <output>7</output></label>',
    ],
    'has an amount': [
      '<label>You owe €420 <input type=password></label>',
      '<label>You owe €420 </label>',
    ],
    'has a number of its own': [
      '<label>Days <b>14</b><input type=password></label>',
      '<label>Days <b>14</b></label>',
    ],
    'has a number in its text': [
      '<label>Loan amount: 5000 <input type=password></label>',
      '<label>Loan amount: 5000 </label>',
    ],
    'names it and has a number': [
      '<label for=p>Your policy number is 12345678</label><input id=p type=password>',
      '<label for="p">Your policy number is 12345678</label>',
    ],
    'has a value in words': [
      '<label>Status: paid <input type=password></label>',
      '<label>Status: paid </label>',
    ],
    'has a sentence': [
      '<label for=p>We need this only once. The premium goes down by a third when you pay by the year.</label><input id=p type=password>',
      '<label for="p">We need this only once. The premium goes down by a third when you pay by the year.</label>',
    ],
    'has an id': [
      '<label id=lb for=p>Password</label><input id=p type=password>',
      '<label id="lb" for="p">Password</label>',
    ],
    'has a part a script may fill': [
      '<label>Days <b id=b></b><input type=password></label>',
      '<label>Days <b id="b"></b></label>',
    ],
    'names a field that stays': [
      '<label for=a>Name</label><input type=password><input id=a>',
      '<label for="a">Name</label><input id="a" autocomplete="off">',
    ],
    'stands before a field that stays': [
      '<label>Name</label><input type=password><input>',
      '<label>Name</label><input autocomplete="off">',
    ],
    'is text beside it': [
      '<p>Write to us <input type=file></p>',
      '<p>Write to us </p>',
    ],
    'is a wrapper with an id': [
      `<div id="d">${PASSWORD}</div>`,
      '<div id="d"></div>',
    ],
    'is a wrapper with a drawing': [
      `<div>${PASSWORD}<svg></svg></div>`,
      '<div><svg></svg></div>',
    ],
  };
  for (const [name, [html, left]] of Object.entries(LABELS))
    for (const scripts of name.includes('script') ? [true] : [true, false])
      test(`the label goes with the field: ${name}, scripts ${scripts ? 'on' : 'off'}`, async ({
        app,
      }) => {
        await app.show(`<p>x</p>${html}`, { scripts });
        await expect.poll(() => rest(app)).toBe(left);
        expect(await app.events()).toEqual([['field']]);
      });
  for (const [name, [html, left]] of Object.entries(NOT_ONLY_ITS_LABEL))
    test(`what stands at a removed field stays when it ${name}`, async ({
      app,
    }) => {
      await app.show(`<p>x</p>${html}`);
      expect(await rest(app)).toBe(left);
      await app.show(
        `<p>x</p>${script(`document.body.insertAdjacentHTML('beforeend', ${JSON.stringify(html)})`)}`,
      );
      await expect(
        app.frame.locator('[type=password], [type=file]'),
      ).toHaveCount(0);
      expect(await rest(app)).toBe(left.replaceAll(' autocomplete="off"', ''));
    });

  test('a script can still draw where a field and its label were', async ({
    app,
  }) => {
    await app.show(
      `<p>x</p><div class=out></div>${script(
        `const out = document.querySelector('.out'); out.innerHTML = '${PASSWORD}'; setTimeout(() => out.append('4'), 300)`,
      )}`,
    );
    await expect.poll(() => rest(app)).toBe('<div class="out">4</div>');
  });

  test('a script finds the label with an id and every wrapper', async ({
    app,
  }) => {
    await app.show(
      `<p>x</p><label id=lb for=p>Password</label><input id=p type=password><div class=out>${PASSWORD}</div><p id=o></p>${script(
        "lb.textContent = 'Fee'; document.querySelector('.out').textContent = '42'; o.textContent = 'end'",
      )}`,
    );
    expect(await rest(app)).toBe(
      '<label id="lb" for="p">Fee</label><div class="out">42</div><p id="o">end</p>',
    );
    expect(await app.events()).toEqual([['field']]);
  });

  test('a page whose script failed is not drawn because it lost a field', async ({
    app,
  }) => {
    await app.show(`${PASSWORD}<div id=chart></div>${script('null.x')}`);
    await expect.poll(() => app.events()).toContainEqual(['failed', 'empty']);
  });

  test('a page that was only such a field is drawn, not failed', async ({
    app,
  }) => {
    await app.show(PASSWORD);
    expect(await app.page.evaluate(() => window.events)).toEqual([
      ['loading'],
      ['field'],
      ['ready'],
    ]);
  });

  test('every field goes, whatever the names in its form are', async ({
    app,
  }) => {
    const names = await app.page.evaluate(() =>
      [Node, Element, HTMLElement].flatMap(({ prototype }) =>
        Object.getOwnPropertyNames(prototype),
      ),
    );
    const fields = names
      .map(
        (name) => `<label>${name} <input type=password name=${name}></label>`,
      )
      .join('');
    for (const page of [
      `<form>${fields}</form>`,
      script(
        `document.body.insertAdjacentHTML('beforeend', '<form>${fields}</form>')`,
      ),
    ]) {
      await app.show(`<p>x</p>${page}`);
      await expect(app.frame.locator('input, label')).toHaveCount(0);
    }
    // The form can also stand right after the label.
    await app.show(
      '<p>x</p><label>P</label><input type=password><form><input name=matches></form>',
    );
    await expect(app.frame.locator('label')).toHaveCount(0);
    await expect(app.frame.locator('input')).toHaveCount(1);
  });

  const DOTS = 'style="-webkit-text-security: disc; display: inline-block"';
  const DOTTED: Record<string, string> = {
    'in a field': `<input class=dots ${DOTS}>`,
    'in a field with a label': `<label>Code <input class=dots ${DOTS}></label>`,
    'in editable text': `<p contenteditable class=dots ${DOTS}>x</p>`,
    'in a part of editable text': `<p contenteditable>Password <span class=dots ${DOTS}>&nbsp;</span></p>`,
    'in a part that is no HTML': `<p contenteditable id=p></p>${script(
      `const part = document.createElementNS('x', 'x'); part.setAttribute('class', 'dots');
      part.textContent = 'xxx'; p.append(part);
      const css = document.createElement('style'); css.textContent = '.dots { -webkit-text-security: disc }'; document.head.append(css)`,
    )}`,
    'in a page that is all editable': `<p class=dots ${DOTS}>x</p>${script("document.designMode = 'on'")}`,
    'in a shadow root': `<p id=h></p>${script(
      `h.attachShadow({ mode: 'open' }).innerHTML = '<p contenteditable><span class=dots ${DOTS}>x</span></p>'`,
    )}`,
  };
  for (const [name, html] of Object.entries(DOTTED))
    test(`text shown as dots is gone with the first letter, ${name}`, async ({
      app,
    }) => {
      await app.show(`<p>x</p>${html}`);
      await app.frame.locator('.dots').click();
      await app.page.keyboard.press('a');
      await expect(app.frame.locator('.dots, label')).toHaveCount(0);
      await expect.poll(() => app.events()).toContainEqual(['field']);
    });

  // Each is code that runs when the reader presses the button of a visual, with
  // `made(html)`: an element from HTML, in the page.
  const mouse = 'new MouseEvent("click", { bubbles: true, cancelable: true })';
  const becomesFile = (code: string) =>
    `const i = made('<input type=checkbox>'); i.onclick = () => { ${code} }; i.click(); i.focus()`;
  const lostLabel = (loses: string, field: string) =>
    `const l = made('<label id=l for=f style="position: fixed; inset: 0">x</label>');
    l.addEventListener('click', () => { ${loses} });
    l.addEventListener('click', () => { ${field} })`;
  const DIALOGS: Record<string, string> = {
    'clicked at once': `const field = () => Object.assign(document.createElement('input'), { type: 'file' });
      const acts = [(i) => i.click(), (i) => i.showPicker(), ...[true, false].map((cancelable) =>
        (i) => i.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable })))];
      for (const inPage of [true, false]) for (const act of acts) {
        const i = field();
        if (inPage) document.body.append(i);
        try { act(i) } catch {}
      }`,
    'from HTML, with events of every kind': `for (const type of ['click', 'DOMActivate', 'keydown', 'keypress', 'keyup']) {
        const more = { bubbles: true, cancelable: true, key: 'Enter', keyCode: 13, charCode: 13, detail: 1 };
        for (const kind of [Event, UIEvent, KeyboardEvent]) made('<input type=file>').dispatchEvent(new kind(type, more));
      }`,
    'in a shadow root': `const s = made('<p></p>').attachShadow({ mode: 'open' });
      s.innerHTML = '<label>x<input type=file></label>';
      s.firstChild.lastChild.dispatchEvent(${mouse}); s.firstChild.dispatchEvent(${mouse})`,
    'outside the page': `const i = made('<input type=file>'); i.remove();
      i.dispatchEvent(new Event('click')); i.dispatchEvent(${mouse}); i.click()`,
    'with a full stack': `let left = 400;
      (function deeper() { try { deeper() } catch {} if (left-- > 0) try { made('<input type=file>').click() } catch {} })()`,
    'a type that changes in the click': becomesFile("i.type = 'file'"),
    'a type that changes, by its attribute': becomesFile(
      "i.setAttribute('Type', 'File'); i.setAttributeNS(null, 'type', 'file')",
    ),
    'a type that changes, by the value of its attribute': becomesFile(
      "for (const name of ['value', 'nodeValue', 'textContent']) i.attributes[0][name] = 'file'",
    ),
    'a type that changes, by another attribute': becomesFile(
      "i.setAttributeNode(made('<p type=file></p>').attributes[0].cloneNode()); i.attributes.setNamedItem(made('<p type=file></p>').attributes[0].cloneNode())",
    ),
    'a type that changes, by a name that changes': becomesFile(
      "let n = 0; i.setAttribute({ toString: () => n++ ? 'x' : 'type' }, { toString: () => 'file' })",
    ),
    'in a label that leaves the page': lostLabel(
      'l.remove()',
      "l.innerHTML = '<input type=file>'",
    ),
    'of a label that leaves the page': lostLabel(
      "window.away = document.createElement('p'); away.append(l)",
      "away.insertAdjacentHTML('beforeend', '<input id=f type=file>')",
    ),
  };
  for (const [name, code] of Object.entries(DIALOGS))
    test(`a file field opens no dialog, ${name}`, async ({ app }) => {
      let dialogs = 0;
      app.page.on('filechooser', () => dialogs++);
      await app.show(
        `<button id=b>x</button>${script(`
          const made = (html) => {
            document.body.insertAdjacentHTML('beforeend', html);
            return document.body.lastElementChild;
          };
          b.onclick = () => { b.onclick = null; window.pressed = true; ${code} }`)}`,
      );
      await app.frame.click('#b');
      await app.page.keyboard.press('Space'); // on the check box
      if (code.includes('<label id=l')) await app.frame.click('#l');
      await app.page.waitForTimeout(500);
      expect(dialogs).toBe(0);
      expect(await app.frame.evaluate('window.pressed')).toBe(true);
    });

  test('a click of a script reaches its listeners and changes a check box', async ({
    app,
  }) => {
    await app.show(
      `<a id=a href="#x">x</a><div id=row><input type=checkbox id=c><label id=l>x</label></div>${script(
        `window.heard = [];
        for (const e of [a, c, l]) e.addEventListener('click', () => heard.push(e.id));
        row.onclick = (e) => { if (e.target !== c) c.click() };
        a.click(); c.click(); l.click(); a.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));`,
      )}`,
    );
    expect(await app.frame.evaluate('[heard, c.checked]')).toEqual([
      ['a', 'c', 'l', 'c', 'a'],
      false,
    ]);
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

// Libraries from the internet. Nothing of them comes, but the rest of the code
// must go on, and learn that it did not come.
const CDN = 'https://cdn.example.invalid/chart.js?d=1';
const MAKES_SCRIPT: Record<string, string> = {
  createElement: `const s = document.createElement('script'); s.src = '${CDN}'; s.async = true;
    s.onload = () => done('loaded'); s.onerror = () => done('failed'); document.head.appendChild(s);`,
  'an attribute': `const s = document.createElement('script'); s.setAttribute('src', '${CDN}');
    s.addEventListener('error', () => done('failed')); document.body.append(s);`,
  'an address set in the page': `const s = document.createElement('SCRIPT');
    const first = document.getElementsByTagName('script')[0]; first.parentNode.insertBefore(s, first);
    s.onerror = () => done('failed'); s.src = '${CDN}';`,
  'a fragment': `document.body.append(document.createRange().createContextualFragment(
    '<script src="${CDN}" onerror="done(\\'failed\\')"><\\/script>'));`,
  'a promise': `new Promise((yes, no) => { const s = document.createElement('script'); s.type = 'module';
    s.crossOrigin = 'anonymous'; s.src = '${CDN}'; s.onload = yes; s.onerror = no;
    document.head.append(s) }).catch(() => done('failed'));`,
};
for (const [name, code] of Object.entries(MAKES_SCRIPT))
  test(`a script from the internet, by ${name}: names its host and runs the rest`, async ({
    app,
  }) => {
    await app.show(
      `<p id=p>x</p>${script(
        `window.told = []; const done = (how) => told.push(how); window.done = done;
        ${code}
        p.textContent = 'the rest';`,
      )}`,
    );
    await expect(app.frame.locator('#p')).toHaveText('the rest');
    await expect
      .poll(() => app.frame.evaluate('window.told'))
      .toEqual(['failed']);
    await expect
      .poll(() => app.events())
      .toEqual([['blocked', 'cdn.example.invalid']]);
  });

test('a script made by a script shows none of its text', async ({ app }) => {
  await app.show(
    `<p>x</p>${script(
      `const s = document.createElement('script'); s.text = 'let a = 1'; s.textContent = 'let b = 2';
      document.body.append(s);
      document.body.insertAdjacentHTML('beforeend', '<script>let c = "3"<\\/script>')`,
    )}`,
  );
  expect(await app.frame.evaluate('document.body.innerText.trim()')).toBe('x');
  expect(await app.events()).toEqual([]);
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
