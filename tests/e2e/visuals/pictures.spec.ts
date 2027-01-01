// Pictures that are part of a visual. The policy allows none in a `data:`
// address, so the frame gives pixels another one, and has an SVG painted.

import { type App, expect, script, test } from './app';

// Each is 16 x 16 pixels, all red.
const PIXELS = {
  png: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAIUlEQVR4nGP8z0AaYCJRPcOoBmIAE1GqkMCoBmIAyaEEAEAuAR9UPEsJAAAAAElFTkSuQmCC',
  jpeg: 'data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABsSFBcUERsXFhceHBsgKEIrKCUlKFE6PTBCYFVlZF9VXVtqeJmBanGQc1tdhbWGkJ6jq62rZ4C8ybqmx5moq6T/2wBDARweHigjKE4rK06kbl1upKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKT/wAARCAAQABADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwChRRRXGfSH/9k=',
  gif: 'data:image/gif;base64,R0lGODdhEAAQAIEAAP8AAAAAAAAAAAAAACwAAAAAEAAQAEAIHQABCBxIsKDBgwgTKlzIsKHDhxAjSpxIsaLFgQEBADs=',
  webp: 'data:image/webp;base64,UklGRjwAAABXRUJQVlA4IDAAAADQAQCdASoQABAAAUAmJaACdLoB+AADsAD+8ut//NgVzXPv9//S4P0uD9Lg/9KQAAA=',
};
const PNG = PIXELS.png;
// Keep the ASCII signature and encode the remaining binary bytes, including non-UTF-8 values.
const GIF =
  'data:image/gif,GIF87a' +
  [...Buffer.from(PIXELS.gif.split(',')[1], 'base64').subarray(6)]
    .map((byte) => '%' + byte.toString(16).padStart(2, '0'))
    .join('');

const svgCode = (attributes: string, color = '#f00') =>
  `<svg xmlns="http://www.w3.org/2000/svg" ${attributes}><rect width="100%" height="100%" fill="${color}"/></svg>`;
const svgAddress = (attributes: string, color?: string) =>
  `data:image/svg+xml,${encodeURIComponent(svgCode(attributes, color))}`;
const SIZED = 'width="40" height="20" viewBox="0 0 40 20"';
const SVG = svgAddress(SIZED);
const BLUE = svgAddress(SIZED, '#00f');
// Browsers can prefer a denser candidate if another image on the page has loaded it already.
const DENSE = svgAddress('width="120" height="60"', '#00f');
// A browser wants only the # written in another way.
const AS_WRITTEN = svgCode(SIZED, '%23f00');
const inAttribute = (code: string) => code.replaceAll('"', '&quot;');

/** The color in the middle of an element, as the reader sees it. */
async function colorOf(app: App, selector: string) {
  const shot = await app.frame.locator(selector).screenshot();
  return app.page.evaluate(
    async (url) => {
      const image = new Image();
      image.src = url;
      await image.decode();
      const pen = document.createElement('canvas').getContext('2d');
      pen?.drawImage(image, -image.width / 2, -image.height / 2);
      const [red = 0, green = 0, blue = 0] =
        pen?.getImageData(0, 0, 1, 1).data ?? [];
      return red > 240 && green < 20 && blue < 20
        ? 'red'
        : [red, green, blue].join();
    },
    `data:image/png;base64,${shot.toString('base64')}`,
  );
}

const BOX = 'style="display: block; width: 40px; height: 20px"';
const img = (src: string) => `<img id=it alt=Dot src="${src}" ${BOX}>`;
const css = (address: string) => `url("${address}") center / 40px 20px`;
/** An SVG without a size of its own, as most icons are. */
const ICON = svgAddress('viewBox="0 0 16 16"');
const added = (code: string) =>
  script(
    `const it = new Image(40, 20); it.id = 'it'; ${code}; document.body.append(it)`,
  );
const js = (text: string) => JSON.stringify(text).replaceAll('<', '\\u003c');

/** Each has an #it that must be red. */
const MARKUP: Record<string, string> = {
  ...Object.fromEntries(
    Object.entries(PIXELS).map(([type, address]) => [
      `a ${type} in an <img>`,
      img(address),
    ]),
  ),
  'pixels in a srcset': `<img id=it srcset="${PNG} 1x, ${PNG} 2x" ${BOX}>`,
  'a percent-encoded GIF': img(GIF),
  'a percent-encoded GIF in CSS': `<style>#it { background: ${css(GIF)} }</style><p id=it ${BOX}></p>`,
  'a percent-encoded GIF in a srcset': `<img id=it srcset="${GIF} 1x, ${GIF} 2x" ${BOX}>`,
  'pixels in a <picture>': `<picture><source srcset="${PNG}"><img id=it ${BOX}></picture>`,
  'pixels in a drawing': `<svg id=it width=40 height=20><image href="${PNG}" width=40 height=40 /></svg>`,
  'wrapped base64 in a drawing': `<svg id=it width=40 height=20><image href="${PNG.replace(/.{48}/g, '$&\n')}" width=40 height=40 /></svg>`,
  'pixels in an older drawing': `<svg id=it width=40 height=20><image xlink:href="${PNG}" width=40 height=40 /></svg>`,
  'pixels in a style sheet': `<style>#it { background: ${css(PNG)} }</style><p id=it ${BOX}></p>`,
  'pixels in a style sheet, without quotes': `<style>#it { background: url(${PNG}) }</style><p id=it ${BOX}></p>`,
  'pixels on several lines': img(
    PNG.replace('base64,', 'base64, ').replace(/.{60}/g, '$&\n      '),
  ),
  'pixels in a style attribute': `<p id=it style='height: 20px; background: ${css(PNG)}'></p>`,
  'an SVG in an <img>': img(SVG),
  'an SVG with percentages and no viewBox': img(
    svgAddress('width="100%" height="100%"'),
  ),
  'an SVG in a srcset': `<img id=it srcset="${SVG} 2x, ${DENSE} 3x" ${BOX}>`,
  'an SVG in a srcset with a fallback SVG': `<img id=it src="${BLUE}" sizes="32px" srcset="${SVG} 80w, ${DENSE} 400w" ${BOX}>`,
  'pixels in a mixed srcset': `<img id=it srcset="${PNG} 2x, ${DENSE} 3x" ${BOX}>`,
  'an SVG in a matching picture source': `<picture><source media="(min-width: 2000px)" srcset="${BLUE}"><source type="image/svg+xml" srcset="${SVG}"><img id=it src="${BLUE}" ${BOX}></picture>`,
  'pixels when a picture source has no usable SVG': `<picture><source srcset="data:image/svg+xml,nothing"><img id=it src="${PNG}" ${BOX}></picture>`,
  'an SVG in an <img>, base64': img(
    `data:image/svg+xml;base64,${btoa(svgCode(SIZED))}`,
  ),
  'an SVG in an <img>, as people write it': img(
    `data:image/svg+xml;utf8,${inAttribute(AS_WRITTEN)}`,
  ),
  'an SVG in a style sheet': `<style>#it { background: ${css(SVG)} }</style><p id=it ${BOX}></p>`,
  'an SVG in a style sheet, as people write it': `<style>#it { background: url('data:image/svg+xml;utf8,${AS_WRITTEN}') }</style><p id=it ${BOX}></p>`,
  'an SVG in a style attribute': `<p id=it style='height: 20px; background: ${css(SVG)}'></p>`,
};
const SCRIPTS: Record<string, string> = {
  'pixels by src': added(`it.src = '${PNG}'`),
  'pixels by an attribute': added(`it.setAttribute('src', '${PNG}')`),
  'pixels by srcset': added(`it.srcset = '${PNG} 2x'`),
  'pixels in HTML': script(`document.body.innerHTML = ${js(img(PNG))}`),
  'pixels in a style sheet of a script': `<p id=it ${BOX}></p>${script(`const s = document.createElement('style'); s.textContent = ${js(`#it { background: ${css(PNG)} }`)}; document.head.append(s)`)}`,
  'pixels in a style attribute of a script': `<p id=it></p>${script(`it.setAttribute('style', ${js(`height: 20px; background: ${css(PNG)}`)})`)}`,
  'pixels in a drawing of a script': `<svg id=it width=40 height=20></svg>${script(`const i = document.createElementNS('http://www.w3.org/2000/svg', 'image'); i.setAttribute('width', 40); i.setAttributeNS('http://www.w3.org/1999/xlink', 'href', '${PNG}'); it.append(i)`)}`,
  'pixels in a drawing, by its property': `<svg id=it width=40 height=20><image width=40 /></svg>${script(`document.querySelector('image').href.baseVal = '${PNG}'`)}`,
  'pixels of a canvas': added(
    `const c = document.createElement('canvas'), pen = c.getContext('2d'); pen.fillStyle = 'red'; pen.fillRect(0, 0, 999, 999); it.src = c.toDataURL()`,
  ),
  'pixels in a blob': added(
    `const c = document.createElement('canvas'), pen = c.getContext('2d'); pen.fillStyle = 'red'; pen.fillRect(0, 0, 999, 999); c.toBlob((file) => { it.src = URL.createObjectURL(file) })`,
  ),
  'an SVG by src': added(`it.src = ${js(SVG)}`),
  'an SVG by srcset': added(`it.srcset = ${js(SVG)}`),
  'an SVG by srcset after setting src and sizes': added(
    `it.src = ${js(BLUE)}; it.sizes = '32px'; it.srcset = ${js(`${SVG} 80w, ${DENSE} 400w`)}`,
  ),
  'an SVG by a source attribute': `<picture><source id=s><img id=it ${BOX}></picture>${script(`s.setAttribute('srcset', ${js(SVG)})`)}`,
  'pixels replacing a pending SVG srcset': added(
    `it.srcset = ${js(BLUE)}; it.srcset = '${PNG}'`,
  ),
  'an SVG by an attribute': added(`it.setAttribute('src', ${js(SVG)})`),
  'an SVG by src in the null namespace': `<img id=it ${BOX}>${script(`it.setAttributeNS(null, 'src', ${js(SVG)})`)}`,
  'an SVG by srcset in the null namespace': `<img id=it ${BOX}>${script(`it.setAttributeNS(null, 'srcset', ${js(SVG)})`)}`,
  'an SVG by src, in the page already': `${img(PNG)}${script(`it.src = ${js(SVG)}`)}`,
  'an SVG in a blob': added(
    `const at = URL.createObjectURL(new Blob([${js(svgCode(SIZED))}], { type: 'image/svg+xml' })); it.src = at; it.onload = () => URL.revokeObjectURL(at)`,
  ),
  'an SVG in a blob that names its charset': added(
    `it.src = URL.createObjectURL(new Blob([${js(svgCode(SIZED))}], { type: 'image/svg+xml;charset=utf-8' }))`,
  ),
  'an SVG in HTML': script(`document.body.innerHTML = ${js(img(SVG))}`),
  'an SVG in HTML that a script adds to': `<div id=d>${img(SVG)}</div>${script("for (let n = 0; n < 9; n++) d.innerHTML += '<i>x</i>'")}`,
  'a copy of an SVG': `<div id=d hidden>${img(SVG)}</div>${script('const copy = it.cloneNode(); d.remove(); document.body.append(copy)')}`,
  'an SVG that is the picture of another': `<p hidden><img src="${SVG}"></p>${added("it.setAttribute('src', document.images[0].getAttribute('src'))")}`,
  'an SVG in a style attribute, by a script': `<p id=it></p>${script(`it.setAttribute('style', ${js(`height: 20px; background: ${css(SVG)}`)})`)}`,
  'an SVG in a style attribute that a script changes': `<p id=it style='background: ${css(SVG)}'></p>${script("it.style.height = '20px'")}`,
  'pixels assigned to a style property': `<p id=it ${BOX}></p>${script(`it.style.backgroundImage = 'url(${PNG})'`)}`,
  'an SVG assigned to a style property': `<p id=it ${BOX}></p>${script(`it.style.background = ${js(css(SVG))}`)}`,
  'an SVG in the new text of a style sheet': `<style id=s></style><p id=it ${BOX}></p>${script(`s.textContent = ${js(`#it { background: ${css(SVG)} }`)}`)}`,
  'pixels in a changed style text node': `<style id=s>p {}</style><p id=it ${BOX}></p>${script(`s.firstChild.data = ${js(`#it { background: ${css(PNG)} }`)}`)}`,
  'an SVG blob assigned to a style property': `<p id=it ${BOX}></p>${script(`const at = URL.createObjectURL(new Blob([${js(svgCode(SIZED))}], { type: 'image/svg+xml' })); it.style.backgroundImage = 'url(' + at + ')'`)}`,
  'an SVG in a style sheet that a script changes': `<style>#it { background: ${css(SVG)} }</style><p id=it></p>${script("it.previousElementSibling.sheet.insertRule('#it { height: 20px }')")}`,
  'an SVG in a style sheet of a script': `<p id=it ${BOX}></p>${script(`const s = document.createElement('style'); s.textContent = ${js(`#it { background: ${css(SVG)} }`)}; document.head.append(s)`)}`,
  'pixels after an SVG': added(
    `it.src = ${js(svgAddress(SIZED, '#00f'))}; it.src = '${PNG}'`,
  ),
  'pixels long after an SVG': added(
    `it.src = ${js(svgAddress(SIZED, '#00f'))}; it.onload = () => { it.onload = null; it.src = '${PNG}' }`,
  ),
  'an SVG drawn on a canvas': `<canvas id=it width=40 height=20></canvas>${script(`const i = new Image(); i.onload = () => it.getContext('2d').drawImage(i, 0, 0); i.src = ${js(SVG)}`)}`,
  'an SVG drawn on a canvas when it is ready': `<canvas id=it width=40 height=20></canvas>${script(`const i = new Image(); i.src = ${js(SVG)}; if (i.complete) document.title = 'too early'; i.decode().then(() => it.getContext('2d').drawImage(i, 0, 0))`)}`,
};
const WATCH = script(
  `window.failures = []; addEventListener('error', ({ target }) => failures.push(target.outerHTML), true)`,
);
for (const [name, html] of Object.entries({ ...MARKUP, ...SCRIPTS }))
  test(`shows ${name}`, async ({ app }) => {
    await app.show(`${WATCH}<p>x</p>${html}`);
    await expect(async () => {
      expect(await colorOf(app, '#it')).toBe('red');
    }).toPass({ timeout: 5000 });
    expect(await app.events()).toEqual([]);
    expect(await app.frame.evaluate('failures')).toEqual([]);
    expect(await app.frame.title()).toBe('');
  });

test('shows the pictures of the page without scripts too', async ({ app }) => {
  await app.show(
    Object.values(MARKUP)
      .map((html, n) => html.replaceAll(/\bit\b/g, `it${n}`))
      .join(''),
    { scripts: false },
  );
  await expect(async () => {
    for (let n = 0; n < Object.keys(MARKUP).length; n++)
      expect(await colorOf(app, `#it${n}`), Object.keys(MARKUP)[n]).toBe('red');
  }).toPass({ timeout: 10_000 });
});

test('an SVG in an <img> is as large as it always was', async ({ app }) => {
  const fluid = svgAddress('viewBox="0 0 40 20"');
  await app.show(
    `<div style="width: 600px">${[
      `<img src="${SVG}">`,
      `<img src="${SVG}" style="width: 200px">`,
      `<img src="${SVG}" height=10>`,
      `<img src="${fluid}">`,
      `<img src="${fluid}" style="width: 200px">`,
      `<img src="${fluid}" style="height: 50px">`,
    ].join('<br>')}</div>`,
  );
  const sizes = () =>
    app.frame.evaluate(() =>
      [...document.images].map((image) => {
        const { width, height } = image.getBoundingClientRect();
        return [width, height];
      }),
    );
  await expect.poll(sizes).toEqual([
    [40, 20],
    [200, 100],
    [20, 10],
    [600, 300],
    [200, 100],
    [100, 50],
  ]);
});

test('a srcset keeps the density of an SVG and waits for its pixels', async ({
  app,
}) => {
  await app.show(
    `<p>x</p>${script(`
      const i = new Image();
      i.srcset = ${js(SVG)} + ' 2x';
      i.decode().then(() => { document.title = [i.naturalWidth, i.naturalHeight].join() });
    `)}`,
  );
  await expect.poll(() => app.frame.title()).toBe('20,10');
  expect(await app.events()).toEqual([]);
});

test('switching to a srcset removes only the sizes the viewer supplied', async ({
  app,
}) => {
  await app.show(
    `<p>x</p>${script(`
    const images = Array.from({length: 4}, () => new Image());
    for (const i of images) i.src = ${js(SVG)};
    Promise.all(images.map(i => i.decode())).then(() => {
      images[1].sizes = '40px';
      images[2].setAttribute('sizes', '40px');
      images[3].setAttributeNS(null, 'sizes', '40px');
      for (const i of images) i.srcset = ${js(`${SVG} 40w, ${DENSE} 120w`)};
      document.title = images.map(i => i.sizes).join();
    });
  `)}`,
  );
  await expect.poll(() => app.frame.title()).toBe(',40px,40px,40px');
  expect(await app.events()).toEqual([]);
});

test('a picture waits for its source and follows media changes', async ({
  app,
}) => {
  await app.show(
    `<picture><source id=s><img id=it ${BOX}></picture>${script(`
      s.srcset = ${js(BLUE)};
      it.decode().then(() => {
        document.title = [it.naturalWidth, it.naturalHeight].join();
        it.src = "${PNG}";
        s.media = "not all";
      });
    `)}`,
  );
  await expect.poll(() => app.frame.title()).toBe('40,20');
  await expect.poll(() => colorOf(app, '#it')).toBe('red');
  expect(await app.events()).toEqual([]);
});

test('revoking an SVG blob leaves the picture but retires its address', async ({
  app,
}) => {
  await app.show(
    `<img id=it ${BOX}><p><img id=copy alt=Harbour></p>
    <picture><source id=s><img id=fallback src="${PNG}"></picture>${script(`
      const at = URL.createObjectURL(new Blob([${js(svgCode(SIZED))}], { type: 'image/svg+xml' }));
      it.onload = () => {
        URL.revokeObjectURL(at);
        copy.src = at;
        s.srcset = at;
      };
      it.src = at;
    `)}`,
  );
  await expect(app.frame.locator('p')).toHaveText('Harbour');
  expect(await colorOf(app, '#it')).toBe('red');
  await expect(app.frame.locator('#fallback')).toHaveJSProperty(
    'naturalWidth',
    16,
  );
});

for (const [limit, count, padding] of [
  ['file count', 1024, 0],
  ['byte size', 300, 100_000],
])
  test(`unused SVG blob addresses expire at the ${limit} limit`, async ({
    app,
  }) => {
    await app.show(
      `<p><img id=old alt=Harbour></p><img id=it ${BOX}>${script(`
      const file = new Blob([${js(svgCode(SIZED))}, ' '.repeat(${padding})], { type: 'image/svg+xml' });
      const first = URL.createObjectURL(file);
      let last;
      for (let n = 0; n < ${count}; n++) last = URL.createObjectURL(file);
      old.src = first;
      it.src = last;
    `)}`,
    );
    await expect(app.frame.locator('p')).toHaveText('Harbour');
    expect(await colorOf(app, '#it')).toBe('red');
  });

test('an SVG without a size is as large as its drawing in CSS', async ({
  app,
}) => {
  await app.show(
    `<style>.icon::before { content: url("${ICON}"); display: inline-block; width: 16px; height: 16px }</style><p class=icon>x</p>`,
  );
  expect(await app.height()).toBeLessThan(100);
});

test('an SVG keeps its shape in a box of another', async ({ app }) => {
  await app.show(
    `<div style="background: #00f; width: 90px"><img id=it src="${ICON}" style="display: block; width: 90px; height: 20px"></div>`,
  );
  const colors = async () =>
    app.page.evaluate(
      async (shot) => {
        const image = new Image();
        image.src = shot;
        await image.decode();
        const pen = document.createElement('canvas').getContext('2d')!;
        pen.drawImage(image, 0, 0, 90, 20);
        return [10, 45, 80].map((x) => pen.getImageData(x, 10, 1, 1).data[0]);
      },
      `data:image/png;base64,${(await app.frame.locator('#it').screenshot()).toString('base64')}`,
    );
  await expect.poll(colors).toEqual([0, 255, 0]);
});

// Red on the left and blue on the right, 30 x 20 each.
const TWO_COLORS = `data:image/svg+xml,${encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="60" height="20"><rect width="30" height="20" fill="#f00"/><rect x="30" width="30" height="20" fill="#00f"/></svg>')}`;

test('an SVG on a canvas has its own size', async ({ app }) => {
  await app.show(
    `<p>x</p>${script(`
      window.seen = [];
      const image = new Image();
      image.onload = () => {
        const draw = (...place) => {
          const pen = Object.assign(document.createElement('canvas'), { width: 90, height: 40 }).getContext('2d');
          pen.drawImage(image, ...place);
          seen.push([10, 40, 70].map((x) => [...pen.getImageData(x, 10, 1, 1).data].map((c) => c > 127 ? 1 : 0).join('')).join(' '));
        };
        draw(0, 0);
        draw(0, 0, 90, 20);
        draw(30, 0, 30, 20, 0, 0, 30, 20);
        seen.push([image.width, image.height, image.naturalWidth, image.naturalHeight].join());
      };
      image.src = ${js(TWO_COLORS)};`)}`,
  );
  await expect
    .poll(() => app.frame.evaluate('seen'))
    .toEqual([
      '1001 0011 0000',
      '1001 1001 0011',
      '0011 0000 0000',
      '60,20,60,20',
    ]);
});

// What a script hears of an <img> with an SVG: one `load` for each, as of any.
const HEARD: Record<string, [string, unknown]> = {
  'made by a script': [
    `const i = new Image(); i.onload = () => heard.push('load'); i.onerror = () => heard.push('error'); i.src = RED`,
    ['load'],
  ],
  'put into the page when it is there': [
    `const i = new Image(); i.onload = () => { heard.push('load'); document.body.append(i) }; i.src = RED`,
    ['load'],
  ],
  'in several places, one after the other': [
    `const i = new Image(); document.body.append(i); let n = 0; i.onload = () => { heard.push('load'); if (n++ < 3) document.body.prepend(i) }; i.src = RED`,
    ['load'],
  ],
  'with one SVG after the other': [
    `const i = new Image(); const all = [RED, BLUE, RED]; i.onload = () => {
      const pen = document.createElement('canvas').getContext('2d'); pen.drawImage(i, 0, 0);
      heard.push(pen.getImageData(5, 5, 1, 1).data[0]); if (all.length) i.src = all.shift() }; i.src = all.shift()`,
    [255, 0, 255],
  ],
  'changed and moved at once': [
    `const i = new Image(); document.body.append(i); i.onload = () => { i.onload = () => heard.push(i.src === BLUE); i.src = BLUE; document.body.prepend(i) }; i.src = RED`,
    [true],
  ],
  'that is none': [
    `const i = new Image(); i.onload = () => heard.push('load'); i.onerror = () => heard.push('error'); i.src = 'data:image/svg+xml,nothing'`,
    ['error'],
  ],
  'that is hidden': [
    `const i = new Image(); i.hidden = true; i.onload = () => heard.push(i.width, i.height); document.body.append(i); i.src = RED`,
    [40, 20],
  ],
};
for (const [name, [code, heard]] of Object.entries(HEARD))
  test(`a script hears once of an SVG ${name}`, async ({ app }) => {
    await app.show(
      `<p>x</p>${script(`window.heard = []; const RED = ${js(SVG)}, BLUE = ${js(svgAddress(SIZED, '#00f'))}; ${code}`)}`,
    );
    await expect.poll(() => app.frame.evaluate('heard')).toEqual(heard);
    await app.page.waitForTimeout(300);
    expect(await app.frame.evaluate('heard')).toEqual(heard);
  });

test('nothing jumps while a script changes an SVG', async ({ app }) => {
  await app.show(
    `<img id=it src="${svgAddress('width="40" height="300"')}">${script(`
      let turn = 0;
      window.change = () => { it.src = ${js(svgAddress('width="40" height="300"'))}.replace('%23f00', '%23' + (100 + turn++)) }`)}`,
  );
  await expect.poll(() => app.height()).toBeGreaterThan(300);
  const heights = await app.frame.evaluate(async () => {
    const seen = new Set();
    for (let n = 0; n < 60; n += 1) {
      if (n % 6 === 0) (window as unknown as { change: () => void }).change();
      await new Promise(requestAnimationFrame);
      seen.add(document.getElementById('it')!.getBoundingClientRect().height);
    }
    return [...seen];
  });
  expect(heights).toEqual([300]);
});

test('the first size a visual tells has its SVG in it', async ({ app }) => {
  await app.page.evaluate(() => {
    addEventListener('message', ({ data }) => {
      const sizes = ((window as unknown as { sizes: unknown[] }).sizes ??= []);
      if (/size|ready/.test(data?.type)) sizes.push(data.height ?? 'ready');
    });
  });
  await app.show(
    `<p>x</p><img src="${svgAddress('width="40" height="300"')}">`,
  );
  const sizes = await app.page.evaluate(
    () => (window as unknown as { sizes: (number | 'ready')[] }).sizes,
  );
  expect(sizes[sizes.indexOf('ready') - 1]).toBeGreaterThan(300);
});

test('each of very many SVGs is there or leaves its text', async ({ app }) => {
  const count = 700;
  await app.show(
    `<p>x</p><div id=d></div>${script(`d.innerHTML = Array.from({ length: ${count} }, (_, n) => '<img alt=dot' + n + ' src="' + ${js(SVG)}.replace('%23f00', '%23' + (100 + n)) + '">').join('')`)}`,
  );
  expect(await app.events()).toEqual([]);
  await expect
    .poll(
      () =>
        app.frame.evaluate(() => {
          const shown = new Set<string>();
          for (const item of document.querySelectorAll<HTMLElement>(
            '#d img, #d .picture-text',
          )) {
            if (
              !item.getClientRects().length ||
              getComputedStyle(item).visibility !== 'visible'
            )
              continue;
            if (item instanceof HTMLImageElement) {
              if (item.complete && item.naturalWidth > 0) shown.add(item.alt);
            } else if (item.innerText) shown.add(item.innerText);
          }
          return shown.size;
        }),
      { timeout: 20_000 },
    )
    .toBe(count);
});

test('a picture that is none leaves its text', async ({ app }) => {
  const pictures = [
    'data:image/png;base64,AAAA',
    'data:image/png;base64,A',
    'data:image/svg+xml,nothing',
  ];
  await app.show(
    pictures.map((src) => `<p><img alt=Harbour src="${src}"></p>`).join('') +
      `<p><img alt=Harbour srcset="${pictures[2]} 1x"></p>` +
      script(
        `document.body.insertAdjacentHTML('beforeend', ${js(`<p><img alt=Harbour src="${pictures[2]}"></p>`)})`,
      ),
  );
  await expect(app.frame.locator('img:visible')).toHaveCount(0);
  await expect(app.frame.locator('p')).toHaveText(Array(5).fill('Harbour'));
});

test('a drawing in the page uses its own parts', async ({ app }) => {
  await app.show(
    `<svg id=it width=40 height=20><defs><linearGradient id=g><stop stop-color="#f00"/></linearGradient>
    <filter id=f><feFlood flood-color="#f00"/></filter><clipPath id=c><rect width=40 height=20 /></clipPath><rect id=r width=40 height=20 /></defs>
    <use href="#r" fill="url(#g)" clip-path="url(#c)"/></svg>
    <p id=filtered style="height: 20px; filter: url(#f)">x</p>`,
  );
  expect(await colorOf(app, '#it')).toBe('red');
  expect(await colorOf(app, '#filtered')).toBe('red');
});
