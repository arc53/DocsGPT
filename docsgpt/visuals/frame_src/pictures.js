// The pictures that are part of a visual: each <img>, and each url(…) in its CSS.
//
// The policy allows pictures at `blob:` addresses, and inner-frame.js gives one to pixels only. So here
//
//   - pixels in a `data:` address get a `blob:` address,
//   - an SVG goes to the outer frame and comes back as pixels.
//
// A picture that is missed stays away, like one from the internet.

const MAX_KEPT_LETTERS = 3e7; // of all pictures: a script can make a new one at each move of a slider

const PIXELS = /data:image\/(?!svg)[\w.+-]+(?:;[\w.=-]+)*;base64,[\w+/%=\r\n\t]+/gi;
const SVG_ADDRESS = /^\s*data:image\/svg\+xml[;,]/i;
const SVG_IN_CSS =
  /url\(\s*(?:"data:image\/svg(?:[^"\\]|\\[^])*"|'data:image\/svg(?:[^'\\]|\\[^])*'|data:image\/svg[^\s"'()]*)\s*\)/gi;
/** The address in `url(…)`. */
const addressIn = (url) => url.replace(/^url\(\s*["']?|["']?\s*\)$/gi, '').replace(/\\([^])/g, '$1');

const bytesOf = (base64) => {
  const letters = atob(decodeURIComponent(base64));
  const bytes = new Uint8Array(letters.length);
  for (let n = 0; n < bytes.length; n++) bytes[n] = letters.charCodeAt(n);
  return bytes;
};

const pictures = new Map(); // { at, letters, and what the outer frame said } by the address each came with
let keptLetters = 0;
/** Gives the pixels in a `data:` address one that the policy allows. */
const keepPicture = (address, { pixels, ...painted }) => {
  const file = new Blob([bytesOf(pixels.slice(pixels.indexOf(',') + 1))]);
  const picture = { ...painted, at: URL.createObjectURL(file), letters: pixels.length };
  pictures.set(address, picture);
  keptLetters += pixels.length;
  for (const [oldest, { at, letters }] of pictures) {
    if (keptLetters <= MAX_KEPT_LETTERS) break;
    keptLetters -= letters;
    pictures.delete(oldest);
    variables.delete(oldest);
    URL.revokeObjectURL(at);
  }
  return picture;
};
/** A text with other addresses for the pixels in it. */
const withPixels = (text) =>
  replaceEach(text, PIXELS, (address) => {
    try {
      return (pictures.get(address) ?? keepPicture(address, { pixels: address })).at;
    } catch {
      return address; // not base64
    }
  });

// ---------- SVG

const svgFiles = new Map(); // by the name a script got for one instead of an address
let svgFileCount = 0;
const nameSvgFile = (file) => {
  const name = `blob:svg-${++svgFileCount}`;
  svgFiles.set(name, file);
  return name;
};
const isSvg = (address) => SVG_ADDRESS.test(address) || svgFiles.has(address);
const readSvg = (address) => {
  if (svgFiles.has(address)) return svgFiles.get(address);
  const [, head, data] = /^([^,]*),([^]*)$/.exec(address);
  if (/;\s*base64\s*$/i.test(head)) return bytesOf(data);
  return decodeURIComponent(data.replace(/%(?![\da-f]{2})/gi, '%25')); // people write width="100%"
};

const asked = new Map(); // what the outer frame has not answered yet, by number
let askedCount = 0;
/**
 * An SVG as { pixels, pixelWidth, width, isFluid }: a PNG in a `data:` address and its width, then the width of the SVG.
 * A fluid one names none, so that is the width of its drawing. Null when it is no SVG.
 */
const paintSvg = (svg) =>
  new Promise((resolve) => {
    asked.set(++askedCount, resolve);
    send('paint', { id: askedCount, svg });
  });
const receivePainted = ({ id, painted }) => {
  asked.get(id)?.(painted);
  asked.delete(id);
};

const paintings = new Map(); // promises of the pictures that are not painted yet, by the address of the SVG
const paintPicture = async (address) => {
  try {
    const painted = await paintSvg(readSvg(address));
    return painted && keepPicture(address, painted);
  } catch {
    return null; // no SVG
  } finally {
    paintings.delete(address);
  }
};
const pictureOfSvg = async (address) => {
  if (pictures.has(address)) return pictures.get(address);
  if (!paintings.has(address)) paintings.set(address, paintPicture(address));
  return paintings.get(address);
};

// ---------- Where pictures go

const svgOf = new WeakMap(); // { address, picture, isPainted, painting } of each <img> with an SVG
const removeSrcset = (image) => ['srcset', 'sizes'].forEach((name) => removeAttribute(image, name));
const showSvg = async (image, svg) => {
  const picture = await pictureOfSvg(svg.address);
  if (svgOf.get(image) !== svg) return; // it has another picture by now
  svg.isPainted = true;
  svg.picture = picture;
  removeSrcset(image);
  if (picture) {
    // `sizes` is how large the picture is by itself.
    if (!picture.isFluid) setAttribute(image, 'sizes', `${picture.width}px`);
    setAttribute(image, 'srcset', `${picture.at} ${picture.pixelWidth}w`);
  }
  // For what reads or copies it. Last: the browser leaves it alone only beside a width in `srcset`, and otherwise tells
  // the visual of an error, as it should for what is no SVG.
  setAttribute(image, 'src', svg.address);
};
const setPicture = (image, address) => {
  if (isSvg(address)) {
    const svg = { address, isPainted: false };
    svgOf.set(image, svg);
    svg.painting = showSvg(image, svg); // the picture before it stays until then, so that nothing jumps
    return;
  }
  if (svgOf.delete(image)) removeSrcset(image);
  const isBase64 = /^\s*data:image\/[^,]*;\s*base64,/i.test(address);
  setAttribute(image, 'src', withPixels(isBase64 ? address.replace(/\s/g, '') : address)); // it can have several lines
};

const variables = new Map(); // names of the CSS variables for SVGs, by address
let variableCount = 0;
/** The CSS variable that has the picture of an SVG as soon as it is painted. */
const variableOf = (address) => {
  if (!variables.has(address)) {
    const name = `--svg-${++variableCount}`;
    variables.set(address, name);
    pictureOfSvg(address).then(
      (picture) =>
        picture &&
        root.style.setProperty(name, `image-set(url("${picture.at}") ${picture.pixelWidth / picture.width}x)`),
    );
  }
  return variables.get(address);
};
/** CSS with other addresses for its pictures. */
const withPictures = (css) =>
  withPixels(replaceEach(css, SVG_IN_CSS, (url) => `var(${variableOf(addressIn(url))}, none)`));

const TAKES_PICTURES = /^(?:src|srcset|style|(?:.*:)?href)$/i;
/** Sets one of these attributes, as a script does. */
const setWithPictures = (element, name, value) => {
  if (element.localName === 'img' && /^src$/i.test(name)) setPicture(element, value);
  else setAttribute(element, name, (/^style$/i.test(name) ? withPictures : withPixels)(value));
};
/** The same for the properties that set them, and what else a script asks an <img> while its SVG is not painted yet. */
const startPictures = () => {
  for (const [prototype, name] of [
    [HTMLImageElement.prototype, 'srcset'],
    [HTMLSourceElement.prototype, 'srcset'],
    [SVGAnimatedString.prototype, 'baseVal'],
  ]) {
    const { set } = Object.getOwnPropertyDescriptor(prototype, name);
    Object.defineProperty(prototype, name, {
      set(value) {
        svgOf.delete(this);
        apply(set, this, [withPixels(toText(value))]);
      },
    });
  }
  const { prototype } = HTMLImageElement;
  const { decode } = prototype;
  const addressOf = savedGetter(prototype, 'src');
  const isComplete = savedGetter(prototype, 'complete');
  Object.defineProperties(prototype, {
    src: {
      get() {
        return svgOf.get(this)?.address ?? addressOf(this);
      },
      set(value) {
        setPicture(this, toText(value));
      },
    },
    complete: {
      get() {
        return svgOf.get(this)?.isPainted !== false && isComplete(this);
      },
    },
    decode: {
      async value() {
        await svgOf.get(this)?.painting;
        return apply(decode, this, []);
      },
    },
  });
  // For a picture that is not on the screen Chrome gives the number of its pixels here.
  for (const [side, natural] of [
    ['width', 'naturalWidth'],
    ['height', 'naturalHeight'],
  ]) {
    const sizeOf = savedGetter(prototype, side);
    Object.defineProperty(prototype, side, {
      get() {
        const isOwnSize = svgOf.get(this)?.picture && !this.getClientRects().length && !this.hasAttribute(side);
        return isOwnSize ? this[natural] : sizeOf(this);
      },
    });
  }
  // A canvas counts in the pixels of a picture, and a painted SVG has more of them than it is large.
  const canvas = CanvasRenderingContext2D.prototype;
  const { drawImage } = canvas;
  canvas.drawImage = function (image, ...place) {
    const picture = svgOf.get(image)?.picture;
    if (picture && place.length === 2) place.push(image.naturalWidth, image.naturalHeight);
    if (picture && place.length === 8) for (let n = 0; n < 4; n++) place[n] *= picture.pixelWidth / image.naturalWidth;
    return apply(drawImage, this, [image, ...place]);
  };
};

/** Changes the pictures of an element that was made from HTML. */
const adoptPictures = (element) => {
  for (const { name, value } of [...element.attributes]) {
    if (!TAKES_PICTURES.test(name) || !/data:image|blob:svg/i.test(value)) continue;
    if (name === 'src' && svgOf.has(element)) continue; // a script only moves it
    setWithPictures(element, name, value);
  }
  if (element.localName === 'style' && /data:image/i.test(element.textContent))
    element.textContent = withPictures(element.textContent);
};
