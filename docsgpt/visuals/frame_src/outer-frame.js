// The page at /api/visual: the outer of the two frames a visual runs in. It makes the inner one, which holds the
// visual.
//
// The inner frame can't be the page itself: only a page around it can forbid it to go to another address (`frame-src
// 'none'` in this page's policy), and an address is a way to send data out.
//
// The visual's code can send every message our own inner script sends. So this page passes on only the types in TO_APP,
// built again field by field, and there is none for opening a link.
(() => {
  'use strict';
  const isDocument = __DOCUMENT_PREVIEW__; // static file, with its own script and message set
  const INNER_SCRIPT = __INNER_SCRIPT__;
  const STYLE = __STYLE__;

  const text = (value, max) => (typeof value === 'string' ? value.slice(0, max) : '');
  const count = (value, max) => (Number.isFinite(value) ? Math.min(max, Math.max(0, Math.ceil(value))) : 0);
  // Each returns the message's data, or nothing to drop it.
  const TO_APP = {
    size: ({ height, width }) => ({ height: count(height, 8000), width: count(width, 10000) }),
    ready: ({ empty }) => ({ empty: empty === true }),
    pong: () => ({}),
    error: ({ message }) => ({ message: text(message, 300) }),
    blocked: ({ what, host }) => (what === 'field' ? { what } : { what: 'internet', host: text(host, 253) }),
    stopped: () => ({ reason: 'loop' }),
    key: ({ key }) => (key === 'Escape' || key === 'Search' ? { key } : undefined),
    pressed: () => ({}),
    sliding: () => ({}),
    charts: (data) => ({ count: count(data.count, 100) }),
    slider: ({ slider, label, value, shown, moved }) =>
      Number.isInteger(slider) && Number.isFinite(value)
        ? { slider, label: text(label, 300), value, shown: text(shown, 300), moved: moved === true }
        : undefined,
    results: ({ results }) => ({
      results: (Array.isArray(results) ? results.slice(0, 6) : []).map((result) => ({
        label: text(result?.label, 300),
        value: text(result?.value, 300),
      })),
    }),
    export: ({ id, format, data }) => {
      const answer = { id: count(id, 1e9) }; // the number the app gave its question
      if (format === 'csv') return { ...answer, data: Array.isArray(data) ? data : null }; // the app checks each cell
      return format === 'png' ? { ...answer, data: text(data, 8e6) } : undefined;
    },
  };
  const fromDocument = {
    ready: () => ({}),
    link: ({ url }) => (typeof url === 'string' && url.length <= 8192 ? { url } : undefined),
  };
  const messages = isDocument ? fromDocument : TO_APP;
  const FROM_APP = ['ping', 'view', 'export'];

  window.trustedTypes?.createPolicy('default', { createHTML: (html) => html }); // for srcdoc below
  const frame = document.createElement('iframe');
  frame.setAttribute('sandbox', isDocument ? 'allow-scripts' : 'allow-scripts allow-forms'); // never allow-same-origin
  const toApp = (type, data) =>
    parent.postMessage({ [isDocument ? 'documentPreview' : 'visual']: 1, type, ...data }, '*');
  const toVisual = (data, transfer = []) => frame.contentWindow.postMessage(data, '*', transfer);

  const themeCss = ({ scheme, vars }) => {
    const colorScheme = scheme === 'dark' ? 'dark' : 'light';
    // Must match in every document, or the browser paints a ground behind the transparent frame.
    document.documentElement.style.colorScheme = colorScheme;
    let rules = `color-scheme:${colorScheme};`;
    for (const [name, value] of Object.entries(vars))
      if (/^--[a-z0-9-]+$/.test(name)) rules += `${name}:${String(value).replace(/[;{}<>]/g, '')};`;
    return `:root{${rules}}`;
  };

  // The pictures of a visual are pixels, so this frame paints its SVGs. See "Pictures" in the README.
  const WIDEST = 1600; // pixels: sharp over the whole width of a visual on a dense screen
  const MOST_PIXELS = 16e6; // of a canvas in Safari
  const MOST_WAITING = 500; // thousands at once would hold up the app in Firefox
  let waiting = 0;
  const paint = async ({ id, svg, intrinsic }) => {
    if (waiting >= MOST_WAITING) {
      toVisual({ type: 'painted', id, painted: null });
      return;
    }
    waiting += 1;
    const image = new Image();
    const room = document.createElement('div');
    room.style.cssText = `position: fixed; visibility: hidden; width: ${WIDEST}px`;
    room.append(image);
    document.body.append(room);
    let painted = null;
    try {
      const file = new Blob([svg], { type: 'image/svg+xml' });
      image.src = URL.createObjectURL(file);
      await image.decode();
      const { width, height } = image.getBoundingClientRect();
      const isFluid = width === WIDEST && image.naturalWidth !== WIDEST; // it says no size
      const drawn = isFluid && /\sviewBox\s*=\s*["']\s*(?:[^"',\s]+[,\s]+){2}([\d.]+)/.exec(await file.text())?.[1];
      // With a density in srcset the browser needs the actual dimensions to apply it, and chooses by the
      // descriptor itself. Extra pixels would change either the size or the choice.
      let dense = isFluid ? 1 : Math.min(8, Math.max(2, Math.floor(WIDEST / Math.max(width, height))));
      if (intrinsic) dense = isFluid ? (image.naturalWidth || 300) / width : 1;
      const density = Math.min(dense, Math.sqrt(MOST_PIXELS / (width * height)));
      const canvas = document.createElement('canvas');
      canvas.width = Math.round(width * density);
      canvas.height = Math.round(height * density);
      canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
      painted = { pixels: canvas.toDataURL(), pixelWidth: canvas.width, width: drawn || width, isFluid };
    } catch {
      // It is no SVG, or has HTML in it: Chrome and Safari give out no pixels of that.
    }
    URL.revokeObjectURL(image.src);
    room.remove();
    waiting -= 1;
    if (frame.isConnected) toVisual({ type: 'painted', id, painted });
  };

  let font = null;
  let loads = 0;
  let pageLoaded = false; // our inner script said so
  const stopIfItLeft = () => {
    if (!frame.isConnected || (loads < 2 && pageLoaded)) return;
    frame.remove();
    toApp('stopped', { reason: 'left' });
  };

  const start = ({ html, lang, theme, font: bytes }) => {
    font = bytes instanceof ArrayBuffer ? bytes : null;
    const language = /^[a-z]{2,3}(-[a-z0-9]{2,8})*$/i.test(lang) ? ` lang="${lang}"` : '';
    const scripts = isDocument || new URLSearchParams(location.search).get('scripts') === 'off' ? 'off' : 'on';
    const escaped = html.replaceAll('&', '&amp;').replaceAll('<', '&lt;');
    // The visual travels as the text of a <textarea>: it is markup only once the inner script has checked it.
    // x-dns-prefetch-control: the header of this page doesn't count for the inner one.
    frame.srcdoc = `<!doctype html>
<html${language} data-scripts="${scripts}">
<head>
<meta http-equiv="x-dns-prefetch-control" content="off">
<style id="theme">${isDocument ? '' : themeCss(theme)}</style>
<style>${STYLE}</style>
</head>
<body><textarea id="page" hidden>
${escaped}</textarea><script>${INNER_SCRIPT}<\/script></body>
</html>`;
    // The page loads once. A second load, or one in which our script didn't run, is another page: usually the error
    // page the browser shows when the visual tried to go somewhere.
    frame.addEventListener('load', () => {
      loads += 1;
      setTimeout(stopIfItLeft, loads > 1 ? 0 : 500);
    });
    document.body.append(frame);
    void frame.offsetHeight; // Firefox: without a layout now, the visual's first script reads empty theme colours
  };

  addEventListener('message', ({ source, data }) => {
    if (!data || typeof data.type !== 'string') return;
    if (frame.isConnected && source === frame.contentWindow) {
      if (data.type === 'started') {
        toVisual({ type: 'font', bytes: font }, font ? [font] : []); // moved, not copied
        font = null;
      } else if (data.type === 'loaded') pageLoaded = true;
      else if (data.type === 'paint') paint(data);
      else if (Object.hasOwn(messages, data.type)) {
        const checked = messages[data.type](data);
        if (checked) toApp(data.type, checked);
      }
    } else if (source === parent) {
      if (!frame.isConnected) {
        if (data.type === 'start') start(data);
      } else if (isDocument) return;
      else if (data.type === 'theme') toVisual({ type: 'theme', css: themeCss(data.theme) });
      else if (FROM_APP.includes(data.type)) toVisual(data);
    }
  });
  toApp('frame');
})();
