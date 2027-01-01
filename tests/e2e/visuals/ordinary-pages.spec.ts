// What models usually write must work, although the scripts of a visual run
// through one `eval` and its HTML is put on the page by ours.

import { expect, script, test } from './app';

const OUT = '<b id=out></b>';
const module = (code: string) => `<script type=module>${code}</script>`;
/** [name, page, what #out says at the end, what to click before] */
const PAGES: [string, string, string, string?][] = [
  [
    'onclick with a function',
    `${OUT}<button id=go onclick="hit()">x</button>${script("function hit() { out.textContent = 'ok' }")}`,
    'ok',
    '#go',
  ],
  [
    'onclick with a top-level let',
    `${OUT}<button id=go onclick="n++; out.textContent = n">x</button>${script('let n = 4')}`,
    '5',
    '#go',
  ],
  [
    'onclick with a const of any name',
    `${OUT}<button id=go onclick="out.textContent = s.value + e.value">x</button>${script("const s = { value: 'o' }, e = { value: 'k' }")}`,
    'ok',
    '#go',
  ],
  [
    'onclick in HTML a script made',
    `${OUT}<div id=list></div>${script(
      "const items = ['a', 'b']; list.innerHTML = items.map((x, i) => `<button id=b${i} onclick=\"pick(${i})\">${x}</button>`).join(''); function pick(i) { out.textContent = items[i] }",
    )}`,
    'b',
    '#b1',
  ],
  [
    'onclick with this and event',
    `${OUT}<button id=go onclick="out.textContent = this.id + event.type">x</button>`,
    'goclick',
    '#go',
  ],
  [
    'el.onclick',
    `${OUT}<button id=go>x</button>${script("go.onclick = () => (out.textContent = 'ok')")}`,
    'ok',
    '#go',
  ],
  [
    'return false in onclick',
    `${OUT}<a id=go href="#x" onclick="out.textContent = 'ok'; return false">x</a>`,
    'ok',
    '#go',
  ],
  [
    'DOMContentLoaded',
    `${OUT}${script("document.addEventListener('DOMContentLoaded', () => (out.textContent = 'ok'))")}`,
    'ok',
  ],
  [
    'load and onload',
    `${OUT}${script("addEventListener('load', () => (out.textContent += 'a')); window.onload = () => (out.textContent += 'b')")}`,
    'ab',
  ],
  [
    'onload of the body',
    `<html><body onload="out.textContent = 'ok'">${OUT}</body></html>`,
    'ok',
  ],
  [
    'a look at readyState',
    `${OUT}${script("const go = () => (out.textContent = 'ok'); document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', go) : go()")}`,
    'ok',
  ],
  [
    'a script in the head',
    `<html><head>${script("document.addEventListener('DOMContentLoaded', () => { document.getElementById('out').textContent = 'ok' })")}</head><body>${OUT}</body></html>`,
    'ok',
  ],
  [
    'a module with a top-level await',
    `${OUT}${module("const x = await Promise.resolve('ok'); out.textContent = x")}`,
    'ok',
  ],
  [
    'a const of an earlier script',
    `${OUT}${script('const DATA = [1, 2, 3]')}${script('out.textContent = DATA.length')}`,
    '3',
  ],
  [
    'the same const in two scripts',
    `${OUT}${script("const a = 1; out.textContent += '1'")}${script("const a = 2; out.textContent += '2'")}${script("out.textContent += '3'")}`,
    '123',
  ],
  [
    'a script that does not parse',
    `${OUT}${script('let = = 1')}${script("out.textContent = 'ok'")}`,
    'ok',
  ],
  [
    'a script that throws',
    `${OUT}${script('nope()')}${script("out.textContent = 'ok'")}`,
    'ok',
  ],
  [
    'names the window has too',
    `${OUT}${script("const name = ['a'], top = 5, status = { x: 1 }; out.textContent = name[0] + top + status.x")}`,
    'a51',
  ],
  [
    'document.currentScript',
    `${OUT}<p id=p>${script("document.currentScript.parentElement.id === 'p' && (out.textContent = 'ok')")}</p>`,
    'ok',
  ],
  [
    'a script that holds data',
    `${OUT}<script type="application/json" id=data>{"a": "<b>&amp;</b>"}</script>${script("out.textContent = JSON.parse(document.getElementById('data').textContent).a")}`,
    '<b>&amp;</b>',
  ],
  [
    'a script that holds a template',
    `${OUT}<script type="text/x-template" id=row data-name="a&quot;b"><i>{{x}}</i></script>${script("const row = document.querySelector('script[type=\"text/x-template\"]'); out.textContent = row.innerHTML.replace('{{x}}', row.dataset.name) + row.text.length + (row instanceof HTMLScriptElement)")}`,
    '<i>a"b</i>12true',
  ],
  [
    'scripts of the page by their number',
    `${OUT}${script("out.textContent = document.scripts.length + (document.scripts[0] === document.currentScript ? 'first' : 'other')")}${script('')}`,
    '2first',
  ],
  [
    'document.write',
    `<p id=p>${script("document.write('<i id=out>ok</i>')")}</p>`,
    'ok',
  ],
  [
    'canvas and requestAnimationFrame',
    `${OUT}<canvas id=c width=20 height=20></canvas>${script("const x = c.getContext('2d'); let n = 0; (function f() { x.fillStyle = '#f00'; x.fillRect(0, 0, 20, 20); if (++n < 5) requestAnimationFrame(f); else out.textContent = x.getImageData(5, 5, 1, 1).data[0] })()")}`,
    '255',
  ],
  [
    'a submit listener',
    `${OUT}<form id=f><input name=a value=7><button id=go>x</button></form>${script("f.addEventListener('submit', (e) => { e.preventDefault(); out.textContent = new FormData(f).get('a') })")}`,
    '7',
    '#go',
  ],
  [
    'onsubmit',
    `${OUT}<form onsubmit="event.preventDefault(); out.textContent = 'ok'"><button id=go>x</button></form>`,
    'ok',
    '#go',
  ],
  [
    'localStorage',
    `${OUT}${script("localStorage.setItem('a', 1); out.textContent = localStorage.getItem('a')")}`,
    '1',
  ],
  [
    'a slider',
    `${OUT}<input id=r type=range min=0 max=9 value=1 oninput="out.textContent = this.value">${script("r.value = 5; r.dispatchEvent(new Event('input'))")}`,
    '5',
  ],
  [
    'setInterval and Intl',
    `${OUT}${script("let n = 0; const t = setInterval(() => { if (++n === 3) { clearInterval(t); out.textContent = new Intl.NumberFormat('en').format(1234.5) } }, 20)")}`,
    '1,234.5',
  ],
  [
    'a custom element',
    `${OUT}<x-a></x-a>${script("class A extends HTMLElement { connectedCallback() { out.textContent = 'ok' } } customElements.define('x-a', A)")}`,
    'ok',
  ],
  [
    'a template',
    `${OUT}<template id=t><i>ok</i></template>${script('out.append(t.content.cloneNode(true))')}`,
    'ok',
  ],
  [
    'a download from a blob',
    `${OUT}<a id=go download=a.csv>x</a>${script("go.href = URL.createObjectURL(new Blob(['a'])); go.click(); out.textContent = 'ok'")}`,
    'ok',
  ],
  ['alert', `${OUT}${script("alert('x'); out.textContent = 'ok'")}`, 'ok'],
  [
    'strict mode',
    `${OUT}${script("'use strict'; const a = 1; function g() { out.textContent = 'ok' }")}${script('g()')}`,
    'ok',
  ],
  [
    'a chain of promises and tasks',
    `${OUT}${script('Promise.all([1, 2].map((n) => new Promise((done) => queueMicrotask(() => done(n * 2))))).then((all) => { out.textContent = all.join() })')}`,
    '2,4',
  ],
];

for (const [name, html, says, click] of PAGES)
  test(name, async ({ app }) => {
    await app.show(html);
    if (click) await app.frame.click(click);
    await expect(app.frame.locator('#out')).toHaveText(says);
  });

test('details and a popover open', async ({ app }) => {
  // The button is above what grows. Below it, it would be in a part of the
  // frame that Chromium has not painted yet, where no reader can press it.
  await app.show(
    '<button popovertarget=q>x</button><details><summary>x</summary>more</details><div popover id=q>hi</div>',
  );
  await app.frame.click('summary');
  await expect(app.frame.getByText('more')).toBeVisible();
  await app.frame.click('button');
  await expect(app.frame.locator('#q')).toBeVisible();
});

test('a link inside the page goes to its part', async ({ app }) => {
  await app.show(
    '<style>p{display:none}p:target{display:block}</style><a href="#two">2</a><p id=one>one</p><p id=two>two</p>',
  );
  await app.frame.click('a');
  await expect(app.frame.locator('#two')).toBeVisible();
  await expect(app.frame.locator('#one')).toBeHidden();
});

test('buttons that go to a part work as often as they are pressed', async ({
  app,
}) => {
  await app.show(
    `<style>p{display:none}p:target{display:block}</style><button id=a onclick="location.hash = 'one'">1</button><button id=b onclick="location.hash = 'two'">2</button><p id=one>one</p><p id=two>two</p>`,
  );
  for (let i = 0; i < 4; i++) {
    await app.frame.click('#a');
    await expect(app.frame.locator('#one')).toBeVisible();
    await app.frame.click('#b');
    await expect(app.frame.locator('#two')).toBeVisible();
  }
  expect((await app.events()).flat()).not.toContain('stopped');
});

test('the body keeps its class and style', async ({ app }) => {
  await app.show(
    '<html lang=de><body class=k style="letter-spacing:3px">x</body></html>',
  );
  expect(
    await app.frame.evaluate(() => [
      document.documentElement.lang,
      document.body.className,
      getComputedStyle(document.body).letterSpacing,
    ]),
  ).toEqual(['de', 'k', '3px']);
});

test('says what went wrong, and shows the rest', async ({ app }) => {
  await app.show(`<p>x</p>${script('nope()')}`);
  const events = await app.events();
  expect(events).toEqual([['error', expect.stringContaining('nope')]]);
  await expect(app.frame.getByText('x')).toBeVisible();
});

test('a page that stays empty counts as not drawn', async ({ app }) => {
  await app.show(script("document.body.innerHTML = ''"));
  expect(await app.events()).toEqual([['failed', 'empty']]);
  await expect(app.page.locator('#box iframe')).toHaveCount(0);
});

test('without its scripts a visual shows, and its controls are off', async ({
  app,
}) => {
  await app.show(
    `<p id=p>x</p><input type=range><button onclick="p.textContent = 'ran'">x</button>${script("p.textContent = 'ran'")}`,
    { scripts: false },
  );
  await expect(app.frame.locator('#p')).toHaveText('x');
  await expect(app.frame.locator('input')).toBeDisabled();
  await expect(app.frame.locator('button')).toBeDisabled();
  expect(await app.events()).toEqual([]);
});

test('a picture that does not load leaves its text, not a broken icon', async ({
  app,
}) => {
  const lost = 'src="https://pictures.example.invalid/a.png"';
  const dot =
    'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
  await app.show(
    `<p id=named><img ${lost} alt="The harbour" width=300 height=200></p>
    <p id=nameless><img ${lost}></p>
    <p id=own><img ${lost} alt=x onerror="this.style.display = 'none'; this.nextElementSibling.hidden = false"><b hidden>Own words</b></p>
    <p id=second><img ${lost} alt=Dot></p>
    <p id=good><img src="${dot}" alt=Good></p>`,
  );
  const { frame } = app;
  await expect(frame.locator('#named')).toHaveText('The harbour');
  await expect(frame.locator('#nameless')).toHaveText('');
  await expect(frame.locator('#own')).toHaveText('Own words');
  await expect(frame.locator('#good')).toHaveText('');
  await expect(frame.locator('img:visible')).toHaveCount(1);

  // It is a picture again once it loads.
  await frame.evaluate((src) => {
    const picture = document.querySelector<HTMLImageElement>('#second img');
    if (picture) picture.src = src;
  }, dot);
  await expect(frame.locator('#second img')).toBeVisible();
  await expect(frame.getByText('Dot')).toBeHidden();
});

test('a visual that is only a picture it may not load counts as not drawn', async ({
  app,
}) => {
  await app.show('<img src="https://pictures.example.invalid/a.png">');
  expect(await app.events()).toEqual([
    ['blocked', 'pictures.example.invalid'],
    ['failed', 'empty'],
  ]);
});

test('a number below its slider stays above the next slider', async ({
  app,
}) => {
  const slider = (id: string) =>
    `<label><span>Days</span> <input type=range> <output id=${id} style="display: block">7</output></label>`;
  await app.show(`<div class=card>${slider('one')}${slider('two')}</div><p>x`);
  const { frame } = app;
  const box = async (at: string) => (await frame.locator(at).boundingBox())!;
  const bottom = ({ y, height }: { y: number; height: number }) => y + height;
  const second = await box('label:nth-child(2)');
  expect(bottom(await box('#one'))).toBeLessThanOrEqual(second.y);
  expect(bottom(await box('#two'))).toBeLessThan(bottom(await box('.card')));
});
