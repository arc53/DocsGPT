// How a page fits the panel. Only numbers, for Word and PDF alike.
//
// A column is where the text of a page stands: { left, right }, measured from the middle of the page in px at 100%. One
// column, one size and one place for the whole file, so nothing moves from page to page.

const SIDE = 12; // px left free at each side of the text
const WORTH_IT = 1.1; // the text must grow by a tenth, or the whole page is better
const STEP = 1.25;
const MIN_ZOOM = 0.25;
const MAX_ZOOM = 4;

const widthOf = ({ left, right }) => right - left;
const middleOf = ({ left, right }) => (left + right) / 2;
/** The column around both; either may be missing. */
const around = (a, b) => (a && b ? { left: Math.min(a.left, b.left), right: Math.max(a.right, b.right) } : a || b);

/**
 * The zoom at which `column` fills a box, never above 100%. Null when the text would hardly grow over `whole`, the zoom
 * that shows the whole page.
 */
const textZoom = (column, boxWidth, whole) => {
  if (!column) return null;
  const zoom = Math.min(1, (boxWidth - 2 * SIDE) / widthOf(column));
  return zoom >= whole * WORTH_IT ? zoom : null;
};

/**
 * How a page has to move and shrink when its own content is cut at `zoom`, for example a sideways page or a wide table:
 * nobody has to scroll sideways to read. Null when nothing is cut.
 */
const intoView = (own, column, zoom, boxWidth) => {
  const middle = middleOf(column) * zoom;
  const half = boxWidth / 2;
  if (own.left * zoom >= middle - half && own.right * zoom <= middle + half) return null;
  const scale = Math.min(1, (boxWidth - 2 * SIDE) / (widthOf(own) * zoom));
  return { scale, shift: middle - scale * middleOf(own) * zoom };
};

/**
 * The column of a file from those of some of its pages. The widest quarter at each side doesn't count: such a page is
 * made smaller on its own. Null when the text is narrower than half a page: a form, a drawing or a few words say
 * nothing about the page.
 */
const usualColumn = (columns, pageWidth) => {
  if (!columns.length) return null;
  const skipped = Math.floor(columns.length / 4);
  const left = columns.map((column) => column.left).sort((a, b) => a - b)[skipped];
  const right = columns.map((column) => column.right).sort((a, b) => b - a)[skipped];
  return right - left > pageWidth / 2 ? { left, right } : null;
};

/** The next zoom after `zoom`, in steps of 5%. */
const steppedZoom = (zoom, to) => {
  const next = Math.round((to === 'in' ? zoom * STEP : zoom / STEP) * 20) / 20;
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, next));
};

/** Calls `act` when the box changed its size, at most every 60 ms while somebody drags the panel's edge. */
const onResize = (box, act) => {
  let waiting = false;
  new ResizeObserver(() => {
    if (waiting) return;
    waiting = true;
    setTimeout(() => {
      waiting = false;
      act();
    }, 60);
  }).observe(box);
};
