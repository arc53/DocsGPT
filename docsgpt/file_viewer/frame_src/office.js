// Word, Excel and PowerPoint files, shown by office-engine: only the file, without its menus, comments or editing.
//
// Fitting a Word file leans on the class names and the `data-setup` attribute of office-engine. Test it again before
// every update.

const MAX_OFFICE_ZOOM = 3; // office-engine takes no more
const MAX_SHEETS = 1000; // the tab limit in fileMessages.ts
const PAGE_GAP = 48; // px left free beside a whole page, as office-engine does
const MAX_WHOLE_ZOOM = 1.25;
const PAINT_WAIT_MS = 5000; // how long the first page may wait for a picture that doesn't come
const ZOOM_WAIT_MS = 100; // until a new zoom can be seen in the page
const PX_PER_PT = 96 / 72;

const officeTheme = ({ scheme, colors }) => ({ mode: scheme, [scheme]: colors });

/**
 * Fits the pages of a Word file, which office-engine can't: its own fit takes the widest page, so one sideways page
 * makes all the others tiny. Here the upright page counts.
 */
const fitWord = (box, controller, changed) => {
  // { text, page }: the columns of this file. Null when it starts with a sideways page: then office-engine's own fit.
  let found;
  let fitted = null; // { fit, column, zoom } while the file is fitted by us
  const scroller = () => box.querySelector('.de-scroll');
  const drawnPages = () =>
    [...box.querySelectorAll('.de-page')].map((element) => ({
      element,
      ...JSON.parse(element.firstElementChild.dataset.setup),
    }));

  /** From the left to the right margin of a page (in pt), wider where a table, a list number or a picture sticks out. */
  const columnOf = ({ element, w, h, ml, mr }) => {
    if (w > h) return { left: (-w / 2) * PX_PER_PT, right: (w / 2) * PX_PER_PT };
    const page = element.getBoundingClientRect();
    const zoom = page.width / (w * PX_PER_PT);
    const middle = (page.left + page.right) / 2;
    const range = document.createRange();
    let column = { left: (ml - w / 2) * PX_PER_PT, right: (w / 2 - mr) * PX_PER_PT };
    for (const part of element.querySelectorAll('.de-page-body :is(.de-p, .de-tbl, img, svg)')) {
      range.selectNode(part);
      const { left, right, width } = range.getBoundingClientRect();
      if (!width || width >= page.width * 0.95) continue; // a background, not a part of the text
      column = around(column, {
        left: (Math.max(left, page.left) - middle) / zoom,
        right: (Math.min(right, page.right) - middle) / zoom,
      });
    }
    return column;
  };
  const wholeZoom = () => Math.min(MAX_WHOLE_ZOOM, (box.clientWidth - PAGE_GAP) / widthOf(found.page));
  const canFitText = () => !!found && textZoom(found.text, box.clientWidth, wholeZoom()) !== null;

  const settlePages = () => {
    for (const page of drawnPages()) {
      const move = fitted && intoView(columnOf(page), fitted.column, fitted.zoom, box.clientWidth);
      page.element.style.scale = move && move.scale < 1 ? move.scale : '';
      page.element.style.translate = move ? `${move.shift}px` : '';
    }
  };
  const centre = () => {
    if (!fitted) return;
    const area = scroller();
    const left = Math.round((area.scrollWidth - area.clientWidth) / 2 + middleOf(fitted.column) * fitted.zoom);
    if (Math.abs(area.scrollLeft - left) > 1) area.scrollLeft = left;
  };
  const fitTo = (fit) => {
    const zoom = fit === 'text' ? textZoom(found.text, box.clientWidth, wholeZoom()) : null;
    fitted = zoom
      ? { wanted: fit, fit, column: found.text, zoom }
      : { wanted: fit, fit: 'page', column: found.page, zoom: wholeZoom() };
    controller.setZoom(fitted.zoom);
    scroller().style.overflowX = 'hidden';
    requestAnimationFrame(() => {
      settlePages();
      centre();
      changed();
      requestAnimationFrame(centre);
    });
  };
  /** The page in view can be smaller than the others: a sideways one, while the file is fitted. */
  const ownScale = () => {
    if (!fitted) return 1;
    const middle = box.getBoundingClientRect().top + box.clientHeight / 2;
    const above = [...box.querySelectorAll('.de-page')].filter(
      (element) => element.getBoundingClientRect().top <= middle,
    );
    return Number(above.at(-1)?.style.scale || 1);
  };

  return {
    canFitText,
    ownScale,
    /** Which fit is on, null when the reader chose a size. */
    fit: (value) => fitted?.fit ?? (value === 'fit' ? 'page' : null),
    zoom(to) {
      if (typeof to === 'string' && found) {
        fitTo(to);
        return;
      }
      fitted = null;
      settlePages();
      scroller().style.overflowX = '';
      controller.setZoom(typeof to === 'string' ? 'fit' : to);
    },
    /** Once the first pages are drawn. */
    start(fit) {
      const pages = drawnPages();
      const upright = pages.filter(({ w, h }) => w <= h);
      if (pages.length && upright[0] === pages[0]) {
        const half = Math.max(...upright.map(({ w }) => (w * PX_PER_PT) / 2));
        found = { text: upright.map(columnOf).reduce(around), page: { left: -half, right: half } };
        fitTo(fit);
      }
      onResize(box, () => fitted && fitTo(fitted.wanted));
      scroller().addEventListener(
        'scroll',
        () => {
          centre();
          changed();
        },
        { passive: true },
      );
      new MutationObserver(() => fitted && settlePages()).observe(box.querySelector('.de-pages'), { childList: true });
    },
  };
};

/** Waits until the first page, slide or sheet can be seen. Tells which of the three it is. */
const officeIsDrawn = (box) =>
  new Promise((resolve) => {
    let since = null;
    const look = () => {
      const shown = box.querySelector('.de-page, .de-slide, .de-grid, .de-xl-chartsheet');
      if (shown && !box.querySelector('.de-spinner, .de-page-skeleton')) {
        since ??= performance.now();
        if (!box.querySelector('[data-de-painting]') || performance.now() - since > PAINT_WAIT_MS) {
          // The name can be wrong: office-engine looks into the file.
          resolve({ 'de-page': 'docx', 'de-slide': 'pptx' }[shown.classList[0]] ?? 'xlsx');
          return;
        }
      }
      setTimeout(look, 30);
    };
    look();
  });

/** Whether office-engine shows nothing of a Word file that has text: it gives up on very deep tables, for example. */
const isLost = async (box, bytes) => {
  if (
    [...box.querySelectorAll('.de-page')].some(
      (page) => page.innerText.trim() || page.querySelector('img, svg, canvas'),
    )
  )
    return false;
  const main = zipParts(bytes).find(({ name }) => /^word\/document\d*\.xml$/i.test(name));
  return !!main && /<w:t[ >][^<]*[^<>\s]<\/w:t>/.test(await readPart(bytes, main, MAX_PART));
};

/** Shows an Office file in `box`. `tell` hears what happens; the result takes the reader's commands. */
const openOffice = async (box, { kind, name, fit, theme, bytes, script, worker }, need, tell) => {
  const names = await fontsOf(kind, new Uint8Array(bytes));
  const files = await Promise.all(names.map(need));
  const fonts = names.flatMap((font, at) => (files[at] ? [officeFont(font, files[at])] : []));
  const startWorker = workersFrom(worker);
  await runScript(script);

  const startEngine = () => {
    const engine = startWorker();
    // office-engine asks for a password itself, in a dialog. The app offers the download instead.
    engine.addEventListener('message', ({ data }) => {
      if (/^(password-required|wrong-password)$/.test(data?.code)) tell.failed('password');
    });
    return engine;
  };
  let isOpen = false;
  const options = {
    src: new Uint8Array(bytes),
    name,
    fonts,
    theme: officeTheme(theme),
    worker: startEngine,
    zoom: kind === 'xlsx' ? 1 : 'fit',
    headless: true,
    toolbar: false,
    editable: false,
    allowEdit: false,
    allowSave: false,
    allowDownload: false,
    allowOpen: false,
    fileMenu: false,
    comments: false,
    thumbnails: false,
    captureSelectAll: false,
    warnBeforeLeaving: false,
    locale: 'en-GB',
    onError: () => {
      if (!isOpen) tell.failed('damaged');
    },
  };
  // Its menus are in English. The browser's own has what a reader needs here.
  addEventListener('contextmenu', (event) => event.stopImmediatePropagation(), true);
  // An error while it draws, and office-engine takes everything away.
  new MutationObserver(() => {
    if (!box.firstElementChild) tell.failed(isOpen ? 'crashed' : 'damaged');
  }).observe(box, { childList: true });
  const view = window.OfficeEngine.mount(box, options);
  const { controller } = view;
  const shown = await officeIsDrawn(box);
  const isBook = shown === 'xlsx';
  if (shown === 'docx' && (await isLost(box, new Uint8Array(bytes)))) throw new Error('Nothing to see');

  // From its hidden tabs: what office-engine says about the sheets leaves out a chart that fills its sheet.
  const tabs = () => [...box.querySelectorAll('.de-tabs [role="tab"]')];
  // The engine publishes its zoom after rendering. Several presses can arrive before that snapshot catches up.
  let pendingZoom = null;
  const report = () => {
    const { zoom, page } = controller.snapshot();
    if (zoom?.value === pendingZoom) pendingZoom = null;
    if (!zoom && !isBook) return; // such a chart has no zoom
    const sheets = isBook ? tabs() : null;
    tell.state({
      place: isBook || !page?.count ? null : { at: page.current, count: page.count },
      originalCount: sheets?.length,
      sheets: sheets
        ? sheets.slice(0, MAX_SHEETS).map((tab, index) => ({
            id: String(index),
            name: tab.textContent,
            current: tab.getAttribute('aria-selected') === 'true',
          }))
        : null,
      zoom: {
        percent: (zoom?.effective ?? 1) * (word?.ownScale() ?? 1) * 100,
        fit: word ? word.fit(zoom.value) : !isBook && zoom.value === 'fit' ? 'page' : null,
        canFitText: !!word?.canFitText(),
      },
    });
  };
  const word = shown === 'docx' ? fitWord(box, controller, report) : null;
  word?.start(fit);
  if (isBook && kind !== 'xlsx') controller.setZoom(1);
  // Two frames: the fitted page is painted when the app shows it.
  await new Promise(afterPaint);
  await Promise.race([picturesArePainted(), new Promise((done) => setTimeout(done, PAINT_WAIT_MS))]);
  isOpen = true;
  controller.subscribe(() => {
    report();
    setTimeout(paintPictures, ZOOM_WAIT_MS); // a chart that grew needs more pixels
  });
  if (isBook)
    new MutationObserver(report).observe(box.querySelector('.de-tabs'), {
      subtree: true,
      attributeFilter: ['aria-selected'],
    });
  report();
  tell.drawn();

  return {
    zoom(to) {
      if (to === 'in' || to === 'out') {
        const current = pendingZoom ?? (controller.snapshot().zoom?.effective ?? 1) * (word?.ownScale() ?? 1);
        pendingZoom = Math.min(MAX_OFFICE_ZOOM, steppedZoom(current, to));
      } else pendingZoom = null;
      if (word) word.zoom(pendingZoom ?? to);
      else controller.setZoom(pendingZoom ?? 'fit'); // a sheet goes back to 100%, a slide fits the width
    },
    openSheet(id) {
      const tab = tabs()[id];
      if (tab) {
        pendingZoom = null; // each sheet has its own zoom
        clickOn(tab);
      }
    },
    setTheme(next) {
      options.theme = officeTheme(next);
      view.update({ ...options });
    },
  };
};
