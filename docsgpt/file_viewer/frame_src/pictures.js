// The pictures a viewer makes as SVG: the charts of office-engine, the small ones in cells, an SVG in a file.
//
// The outer frame paints them and sends the pixels back: as many as the picture takes on the screen, and more when it
// grows. Only an <img> gets them. An SVG behind a shape (a pattern, a gradient from all sides) stays away, and
// office-engine has a plain colour under it.

const SVG_ADDRESS = /^(?:svg:|data:image\/svg\+xml[;,])/i;
const MAX_PICTURE_PIXELS = 4_000_000;
const MAX_PAINTED = 2000; // kept for scrolling back; a sheet can have a small chart in every row
const LOST_AFTER_MS = 5000; // an <img> that is in no page after that is not needed

const svgs = new Map(); // by the name the viewer got instead of an address
let named = 0;
const nameSvg = (svg) => {
  named += 1;
  svgs.set(`svg:${named}`, svg);
  return `svg:${named}`;
};
const readSvg = (address) => {
  if (svgs.has(address)) return svgs.get(address);
  const [, head, data] = /^([^,]*),([^]*)$/.exec(address);
  return head.endsWith(';base64')
    ? Uint8Array.from(atob(data), (letter) => letter.charCodeAt(0))
    : decodeURIComponent(data);
};

const unanswered = new Map(); // what the outer frame was asked for
let asks = 0;
const pixelsOf = (svg, width, height) =>
  new Promise((resolve) => {
    asks += 1;
    unanswered.set(asks, resolve);
    send('svg', { id: asks, svg, width, height });
  });
const receivePixels = ({ id, pixels }) => {
  unanswered.get(id)?.(pixels);
  unanswered.delete(id);
};

const painted = new Map(); // { width, ready: the address of the pixels, or null } by the address of the SVG
const discard = (picture) => picture?.ready.then((pixels) => pixels && revokeAddress(pixels));
const forget = (address) => {
  discard(painted.get(address));
  painted.delete(address);
};
const revokeAddress = URL.revokeObjectURL.bind(URL);
URL.revokeObjectURL = (address) => {
  if (svgs.delete(address)) forget(address);
  else revokeAddress(address);
};

const setAddress = (image, address) => setAttribute(image, 'src', address);
const shown = new Map(); // { address, since } by the <img>
/** Request more pixels when an image grows. Keep the previous copy until the new one succeeds. */
const requestPixels = (image, address) => {
  const { width, height } = image.getBoundingClientRect();
  const sharp = Math.min(window.devicePixelRatio, Math.sqrt(MAX_PICTURE_PIXELS / Math.max(1, width * height)));
  const wanted = Math.ceil(width * sharp);
  const previous = painted.get(address);
  if (previous && wanted <= previous.width * 1.1) return;
  const ready = Promise.resolve()
    .then(() => pixelsOf(readSvg(address), wanted, Math.ceil(height * sharp)))
    .then((pixels) => pixels && pictureAddress(pixels))
    .catch(() => null)
    .then((pixels) => {
      if (!pixels) return previous?.ready ?? null;
      discard(previous);
      return pixels;
    });
  painted.delete(address);
  painted.set(address, { width: wanted, ready });
  if (painted.size > MAX_PAINTED) forget(painted.keys().next().value);
};
const showPixels = (image, address) => {
  const picture = painted.get(address);
  picture?.ready.then((pixels) => {
    if (shown.get(image)?.address !== address || painted.get(address) !== picture) return;
    if (image.getAttribute('src') !== (pixels ?? address)) setAddress(image, pixels ?? address);
  });
};
let isLooking = false;
/** Looks through the pictures in the next frame, when their size is known. */
const paintPictures = () => {
  if (isLooking) return;
  isLooking = true;
  requestAnimationFrame(() => {
    isLooking = false;
    for (const [image, { address, since }] of shown) {
      if (image.isConnected) requestPixels(image, address);
      else if (performance.now() - since > LOST_AFTER_MS) shown.delete(image);
      else paintPictures(); // React makes an element some time before it puts it in the page
    }
    // A later image can request a larger copy of the same SVG. All copies wait for the final request.
    for (const [image, { address }] of shown) if (image.isConnected) showPixels(image, address);
  });
};
/** Once the pictures in the page are painted. */
const picturesArePainted = () => Promise.all([...painted.values()].map(({ ready }) => ready));

// An <img> with an SVG gets no `src` until there are pixels.
const { setAttribute: guardedSetAttribute } = Element.prototype;
const setSource = (image, value) => {
  const address = String(value);
  if (SVG_ADDRESS.test(address)) {
    shown.set(image, { address, since: performance.now() });
    paintPictures();
  } else {
    shown.delete(image);
    setAddress(image, address);
  }
};
Object.defineProperties(HTMLImageElement.prototype, {
  setAttribute: {
    value(name, value) {
      if (name === 'src') setSource(this, value);
      else apply(guardedSetAttribute, this, [name, value]);
    },
  },
  src: {
    get: Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src').get,
    set(value) {
      setSource(this, value);
    },
  },
});

// office-engine puts effects of a picture into its pixels, and until then a slide has no background. Chrome makes a file
// of them only when it has nothing else to do, often seconds later. This way it does so at once.
HTMLCanvasElement.prototype.toBlob = function (done, ...format) {
  const [head, data] = this.toDataURL(...format).split(',');
  const bytes = Uint8Array.from(atob(data), (letter) => letter.charCodeAt(0));
  const file = data ? new Blob([bytes], { type: /^data:([^;]*)/.exec(head)[1] }) : null; // null for an empty canvas
  setTimeout(() => done(file));
};
