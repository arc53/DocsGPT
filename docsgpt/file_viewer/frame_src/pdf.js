// PDF files, shown by PDF.js: for each page a picture, and over it the text to select and the links. Only pages near
// the view exist, so a file of 500 pages takes no more memory than one of five.
//
// What a PDF can do beyond that is left out: its scripts, its forms (XFA too: their values are shown, nothing can be
// filled in or sent) and the files attached to it.

const GAP = 16; // px around each page
const MAX_WHOLE_PAGE = 1.6;
const MAX_PAGES = 5000; // a browser can't scroll further
const MAX_CANVAS_PIXELS = 16_000_000; // Safari draws nothing on a larger one, and WebKit crashed on a very large map
const MAX_IMAGE_PIXELS = 2 ** 28;
const DRAW_WAIT_MS = 120; // after the last change of size: until then the old picture is stretched
const COLUMN_PAGES = 10; // how many pages are read to find the text column
const PT = 96 / 72;
const FONT_FOLDER = 'pdf/standard_fonts/';
const DATA_FOLDERS = { cMapUrl: 'pdf/cmaps/', standardFontDataUrl: FONT_FOLDER };

// PDF.js has its decoders for JPEG 2000 and for JBIG2 and fax pictures as WebAssembly, which our policy doesn't allow,
// and as plain scripts. For the first such picture its worker imports `<address><file name>`. At the address it gets
// is this module, which asks the page for the file of that name.
const DECODERS = ['openjpeg_nowasm_fallback.js', 'jbig2_nowasm_fallback.js'];
const DECODER_LOADER = `
const { port1, port2 } = new MessageChannel();
const address = await new Promise((resolve) => {
  port1.onmessage = ({ data }) => resolve(data);
  postMessage({ decoder: import.meta.url.split('#/')[1] }, [port2]);
});
export default (await import(address)).default;`;
const answerDecoders = (worker, need, tell) => {
  worker.addEventListener('message', async ({ data, ports }) => {
    if (!DECODERS.includes(data?.decoder)) return;
    const decoder = await need(`pdf/wasm/${data.decoder}`);
    if (decoder) ports[0].postMessage(scriptAddress(decoder));
    else tell.failed('slow'); // without it a scanned page would be white, and nobody would know why
  });
};

/**
 * For Arial and Helvetica that a PDF doesn't hold, PDF.js takes the reader's own or else the address of one of our
 * fonts. The frame can't load an address, so it asks the app for the font of that name.
 */
const loadFontsByName = (need) => {
  const PageFontFace = window.FontFace;
  window.FontFace = class extends PageFontFace {
    #family;
    #ours;
    #look;
    constructor(family, source, look) {
      const [address, name] =
        (typeof source === 'string' && /,?url\(pdf\/standard_fonts\/([\w-]+\.ttf)\)/.exec(source)) || [];
      super(family, name ? source.replace(address, '') : source, look);
      this.#family = family;
      this.#ours = name;
      this.#look = look;
    }
    async load() {
      try {
        return await super.load();
      } catch (error) {
        const bytes = this.#ours && (await need(FONT_FOLDER + this.#ours));
        if (!bytes) throw error;
        const face = new PageFontFace(this.#family, bytes, this.#look);
        document.fonts.add(face);
        return face.load();
      }
    }
  };
};

/** Shows a PDF in `box`. `tell` hears what happens; the result takes the reader's commands. */
const openPdf = async (box, { fit, theme, bytes, script, worker }, need, tell) => {
  loadFontsByName(need);
  const startWorker = workersFrom(worker);
  await runScript(script);
  const pdfjs = window.pdfjsLib;
  const pdfWorker = startWorker();
  answerDecoders(pdfWorker, need, tell);
  pdfjs.GlobalWorkerOptions.workerPort = pdfWorker;
  const task = pdfjs.getDocument({
    data: new Uint8Array(bytes),
    ...DATA_FOLDERS,
    wasmUrl: `${scriptAddress(DECODER_LOADER)}#/`,
    useWasm: false,
    useWorkerFetch: false,
    BinaryDataFactory: class {
      async fetch({ kind, filename }) {
        const data = DATA_FOLDERS[kind] && (await need(DATA_FOLDERS[kind] + filename));
        if (!data) throw new Error(`No ${filename}`);
        return new Uint8Array(data);
      }
    },
    disableWorkerRendering: true,
    enableXfa: false,
    maxImageSize: MAX_IMAGE_PIXELS,
  });
  task.onPassword = () => tell.failed('password');
  const file = await task.promise;

  // `size` in px at 100%. Until a page is read, it counts as large as the first.
  const pages = [];
  /** Reads a page. Whether it has another size than it counted for. */
  const read = async (page) => {
    if (page.proxy) return false;
    page.proxy = await file.getPage(page.number);
    const { width, height } = page.proxy.getViewport({ scale: PT });
    const isOther = width !== page.size?.width || height !== page.size.height;
    page.size = { width, height };
    return isOther;
  };
  for (let number = 1; number <= Math.min(file.numPages, MAX_PAGES); number += 1)
    pages.push({ number, top: GAP, zoom: 1, size: undefined });
  const [first] = pages;
  await read(first);
  for (const page of pages) page.size ??= first.size;

  box.classList.add('pdf');
  box.tabIndex = 0; // for the arrow keys
  const paper = box.appendChild(document.createElement('div'));
  paper.className = 'pages';

  // ---------- Size and place of the pages

  let chosen = fit; // 'page', 'text' or a number
  let column; // of the text; undefined until it is searched
  let at = 0; // the page in view
  const isSideways = ({ size }) => size.width > size.height;
  const wholeZoom = ({ size }) => Math.min(MAX_WHOLE_PAGE, (box.clientWidth - 2 * GAP) / size.width);
  const textZoomNow = () => textZoom(column, box.clientWidth, wholeZoom(first));
  const fitNow = () => {
    if (typeof chosen === 'number') return null;
    return chosen === 'text' && textZoomNow() ? 'text' : 'page';
  };
  const move = (page) =>
    fitNow() === 'text' && page.own && !isSideways(page)
      ? intoView(page.own, column, page.zoom, box.clientWidth)
      : null;
  const report = () => {
    const page = pages[at];
    tell.state({
      place: { at: at + 1, count: pages.length },
      originalCount: file.numPages,
      sheets: null,
      zoom: { percent: page.zoom * (move(page)?.scale ?? 1) * 100, fit: fitNow(), canFitText: textZoomNow() !== null },
    });
  };
  let paperWidth = 0;
  /** Puts a page that exists in its place. */
  const place = (page) => {
    const moved = move(page);
    const aside = fitNow() === 'text' && !isSideways(page) ? middleOf(column) * page.zoom : 0;
    Object.assign(page.element.style, {
      top: `${page.top}px`,
      left: `${(paperWidth - page.size.width * page.zoom) / 2 - aside}px`,
      width: `${page.size.width * page.zoom}px`,
      height: `${page.size.height * page.zoom}px`,
      scale: moved && moved.scale < 1 ? moved.scale : '',
      translate: moved ? `${moved.shift}px` : '',
    });
    page.element.style.setProperty('--total-scale-factor', page.zoom * PT);
  };
  /** Gives every page its size and place. What was at the top of the view stays there. */
  const layOut = () => {
    const isFit = fitNow();
    const zoom = { text: textZoomNow(), page: wholeZoom(first) }[isFit] ?? chosen;
    const anchor = pages[box.scrollTop ? pageAt(box.scrollTop) : 0];
    const past = box.scrollTop - anchor.top;
    const height = anchor.size.height * anchor.zoom;
    const inPage = Math.min(height, Math.max(0, past));
    const middle = (box.scrollLeft + box.clientWidth / 2) / Math.max(1, box.scrollWidth);
    let top = GAP;
    paperWidth = box.clientWidth;
    for (const page of pages) {
      // A page wider than the others is shown whole too.
      const fits = isFit === 'page' || (isFit === 'text' && isSideways(page));
      page.zoom = fits ? Math.min(zoom, wholeZoom(page)) : zoom;
      page.top = top;
      top += page.size.height * page.zoom + GAP;
      if (!isFit) paperWidth = Math.max(paperWidth, page.size.width * page.zoom + 2 * GAP);
    }
    box.style.overflowX = isFit ? 'hidden' : '';
    Object.assign(paper.style, { width: `${paperWidth}px`, height: `${top}px` });
    for (const page of pages) if (page.element) place(page);
    box.scrollTop = anchor.top + (inPage / height) * anchor.size.height * anchor.zoom + past - inPage;
    box.scrollLeft = isFit ? 0 : middle * box.scrollWidth - box.clientWidth / 2;
    look();
    report();
  };
  /** The last page that starts above `y`. */
  const pageAt = (y) => {
    let low = 0;
    let high = pages.length - 1;
    while (low < high) {
      const middle = Math.ceil((low + high) / 2);
      if (pages[middle].top <= y) low = middle;
      else high = middle - 1;
    }
    return low;
  };

  // ---------- Drawing, one page at a time

  let drawing = null; // { page, zoom, task }
  let drawTimer;
  let status = 'opening';
  const isNear = ({ top, size, zoom }, views) => {
    const height = box.clientHeight;
    return top + size.height * zoom > box.scrollTop - views * height && top < box.scrollTop + (views + 1) * height;
  };
  const remove = (page) => {
    page.element.querySelector('canvas')?.setAttribute('width', 0); // Safari keeps its memory for a while otherwise
    page.element.remove();
    page.element = page.drawnZoom = null;
    page.proxy?.cleanup();
  };
  const add = (page) => {
    page.element = paper.appendChild(document.createElement('div'));
    page.element.className = 'page';
    page.element.dataset.page = page.number;
    // In the order of the file, for a screen reader and for selecting over two pages.
    const after = [...paper.children].find((other) => Number(other.dataset.page) > page.number);
    if (after) paper.insertBefore(page.element, after);
    place(page);
  };
  /** Adds the pages near the view, takes away the others, and notes which one the reader sees. */
  const look = () => {
    const middle = pageAt(box.scrollTop + box.clientHeight / 2);
    for (const page of pages.filter(({ element }) => element)) if (!isNear(page, 2)) remove(page);
    for (let next = middle; next < pages.length && isNear(pages[next], 1); next += 1)
      if (!pages[next].element) add(pages[next]);
    for (let next = middle - 1; next >= 0 && isNear(pages[next], 1); next -= 1)
      if (!pages[next].element) add(pages[next]);
    if (middle !== at) {
      at = middle;
      report();
    }
  };
  const drawText = async (page) => {
    const words = await page.proxy.getTextContent();
    const layer = document.createElement('div');
    layer.className = 'textLayer';
    const viewport = page.proxy.getViewport({ scale: page.zoom * PT });
    await new pdfjs.TextLayer({ textContentSource: words, container: layer, viewport }).render();
    page.own = columnOf(page, words);
    return layer;
  };
  const draw = async (page) => {
    if (await read(page)) layOut();
    const { zoom, element } = page;
    if (!element) return;
    drawing.zoom = zoom;
    const viewport = page.proxy.getViewport({ scale: zoom * PT });
    const most = Math.sqrt(MAX_CANVAS_PIXELS / (viewport.width * viewport.height));
    const sharp = Math.min(most, Math.max(2, window.devicePixelRatio));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.floor(viewport.width * sharp));
    canvas.height = Math.max(1, Math.floor(viewport.height * sharp));
    drawing.task = page.proxy.render({ canvas, viewport, transform: [sharp, 0, 0, sharp, 0, 0] });
    await drawing.task.promise;
    if (page.element !== element) return;
    const old = element.querySelector('canvas');
    page.drawnZoom = zoom;
    if (old) {
      old.replaceWith(canvas);
      old.width = 0;
      return;
    }
    element.prepend(canvas);
    // Damaged links don't take the text with them.
    const layers = await Promise.allSettled([drawText(page), drawLinks(page)]);
    if (page.element !== element) return;
    element.append(...layers.flatMap(({ value }) => value ?? []));
    place(page);
  };
  const drawNext = async () => {
    if (status === 'failed') return;
    if (drawing) {
      if (isNear(drawing.page, 1) && drawing.page.zoom === drawing.zoom) return;
      drawing.task?.cancel(); // drawn for nothing
      return;
    }
    const waiting = pages.filter((page) => page.element && page.drawnZoom !== page.zoom);
    if (!waiting.length) return;
    const page = waiting.find((other) => isNear(other, 0)) ?? waiting[0];
    drawing = { page, zoom: page.zoom };
    try {
      await draw(page);
      if (status === 'opening' && page.drawnZoom) {
        status = 'drawn';
        afterPaint(() => status === 'drawn' && tell.drawn());
      }
    } catch (error) {
      // A cancelled page can be drawn again. For a real failure offer the original instead of a blank page.
      if (error?.name !== 'RenderingCancelledException') {
        status = 'failed';
        tell.failed('damaged');
        return;
      }
    }
    drawing = null;
    drawSoon(0);
  };
  const drawSoon = (wait) => {
    clearTimeout(drawTimer);
    drawTimer = setTimeout(drawNext, wait);
  };

  // ---------- Links

  const goTo = async (target) => {
    const place = typeof target === 'string' ? await file.getDestination(target) : target;
    if (!Array.isArray(place)) return;
    const [ref, { name } = {}, ...values] = place;
    const index = Number.isInteger(ref) ? ref : await file.getPageIndex(ref);
    const page = pages[index];
    if (!page) return;
    if (await read(page)) layOut();
    const y = { XYZ: values[1], FitH: values[0], FitBH: values[0], FitR: values[3] }[name];
    const down = Number.isFinite(y) ? page.proxy.getViewport({ scale: PT }).convertToViewportPoint(0, y)[1] : 0;
    box.scrollTop = page.top + Math.min(Math.max(0, down), page.size.height) * page.zoom - GAP;
  };
  const NAMED = {
    FirstPage: () => 0,
    PrevPage: () => at - 1,
    NextPage: () => at + 1,
    LastPage: () => pages.length - 1,
  };
  const drawLinks = async (page) => {
    const layer = document.createElement('div');
    layer.className = 'links';
    const viewport = page.proxy.getViewport({ scale: PT });
    for (const { subtype, rect, url, dest, action } of await page.proxy.getAnnotations()) {
      if (subtype !== 'Link' || !(url || dest || Object.hasOwn(NAMED, action))) continue;
      const [x1, y1] = viewport.convertToViewportPoint(rect[0], rect[1]);
      const [x2, y2] = viewport.convertToViewportPoint(rect[2], rect[3]);
      const link = document.createElement(LINK_TAG);
      link.setAttribute('role', 'link');
      link.tabIndex = 0;
      Object.assign(link.style, {
        left: `${(Math.min(x1, x2) / viewport.width) * 100}%`,
        top: `${(Math.min(y1, y2) / viewport.height) * 100}%`,
        width: `${(Math.abs(x2 - x1) / viewport.width) * 100}%`,
        height: `${(Math.abs(y2 - y1) / viewport.height) * 100}%`,
      });
      if (url) link.setAttribute('href', url);
      else {
        const follow = () => goTo(dest ?? [NAMED[action]()]).catch(() => {});
        link.addEventListener('click', follow);
        link.addEventListener('keydown', ({ key }) => key === 'Enter' && follow());
      }
      layer.append(link);
    }
    return layer;
  };

  // ---------- The text column

  /** From the first to the last letter of a page. Turned text, like a stamp at the side, doesn't count. */
  const columnOf = ({ proxy, size }, { items }) => {
    const { transform } = proxy.getViewport({ scale: PT });
    let found = null;
    for (const { str, transform: own, width } of items) {
      if (!str?.trim()) continue;
      const [a, b, , , x] = pdfjs.Util.transform(transform, own);
      if (Math.abs(b) >= Math.abs(a)) continue;
      const left = x - size.width / 2;
      found = around(found, { left, right: left + width * PT });
    }
    return found;
  };
  /** From up to ten upright pages, spread over the file. */
  const findColumn = async () => {
    column = null;
    if (isSideways(first)) return;
    const every = Math.ceil(pages.length / COLUMN_PAGES);
    const columns = [];
    for (let index = 0; index < pages.length; index += every) {
      const page = pages[index];
      await read(page);
      if (isSideways(page)) continue;
      const own = columnOf(page, await page.proxy.getTextContent());
      if (own) columns.push(own);
    }
    column = usualColumn(columns, first.size.width);
  };

  const setTheme = ({ colors }) => {
    document.body.style.background = colors.bg;
  };
  setTheme(theme);
  if (fit === 'text') await findColumn();
  layOut();
  const changeSize = () => {
    layOut();
    drawSoon(DRAW_WAIT_MS);
  };
  await drawNext();
  if (status === 'failed') return;
  onResize(box, changeSize);
  box.addEventListener(
    'scroll',
    () => {
      look();
      drawSoon(0);
    },
    { passive: true },
  );

  // The rest of the file, without holding up the first page.
  const readRest = async () => {
    let areOther = false;
    for (const page of pages) {
      if (await read(page)) areOther = true;
      if (!areOther || (page.number % 200 && page !== pages.at(-1))) continue;
      areOther = false;
      changeSize();
    }
    if (column === undefined) await findColumn();
    report();
  };
  readRest().catch(() => {}); // a damaged page keeps the size of the first

  return {
    zoom(to) {
      const page = pages[at];
      chosen = to === 'in' || to === 'out' ? steppedZoom(page.zoom * (move(page)?.scale ?? 1), to) : to;
      changeSize();
    },
    openSheet() {},
    setTheme,
  };
};
