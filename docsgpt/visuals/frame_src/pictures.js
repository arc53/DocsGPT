// The pictures that are part of a visual: each <img>, and each url(…) in its CSS.
//
// The policy allows pictures at `blob:` addresses, and inner-frame.js gives one to pixels only. So here
//
//   - pixels in a `data:` address get a `blob:` address,
//   - an SVG goes to the outer frame and comes back as pixels.
//
// A picture that is missed stays away, like one from the internet.

const MAX_KEPT_LETTERS = 3e7; // of all pictures: a script can make a new one at each move of a slider
const MAX_SVG_BYTES = 3e7; // source blobs have a life of their own, even if no picture ever uses them
const MAX_SVG_FILES = 1024;

// Base64 can span lines. For other data leave the commas between srcset candidates and CSS delimiters in place.
const PIXELS = /data:image\/(?!svg)[\w.+-]+(?:;[\w.=-]+)*?(?:;base64,[\w+/%=\r\n\t]+|,[^\s"'()#]+(?<!,))/gi;
const SVG_ADDRESS = /^\s*data:image\/svg\+xml[;,]/i;
const SVG_IN_CSS =
  /url\(\s*(?:"data:image\/svg(?:[^"\\]|\\[^])*"|'data:image\/svg(?:[^'\\]|\\[^])*'|data:image\/svg[^\s"'()]*|["']?blob:svg-\d+["']?)\s*\)/gi;
/** The address in `url(…)`. */
const addressIn = (url) => url.replace(/^url\(\s*["']?|["']?\s*\)$/gi, '').replace(/\\([^])/g, '$1');

const bytesOf = (data, base64) => {
  // A percent escape can be any binary byte, including one that isn't valid UTF-8.
  const letters = base64
    ? atob(decodeURIComponent(data))
    : data.replace(/%([\da-f]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
  const bytes = new Uint8Array(letters.length);
  for (let n = 0; n < bytes.length; n++) bytes[n] = letters.charCodeAt(n);
  return bytes;
};

const pictures = new Map(); // { at, letters, and what the outer frame said } by the address each came with
let keptLetters = 0;
/** Gives the pixels in a `data:` address one that the policy allows. */
const keepPicture = (address, { pixels, ...painted }) => {
  const comma = pixels.indexOf(',');
  const file = new Blob([bytesOf(pixels.slice(comma + 1), /;base64$/i.test(pixels.slice(0, comma)))]);
  const letters = pixels.length + (address === pixels ? 0 : address.length);
  const picture = { ...painted, at: URL.createObjectURL(file), letters };
  pictures.set(address, picture);
  keptLetters += letters;
  for (const [oldest, { at, letters }] of pictures) {
    if (keptLetters <= MAX_KEPT_LETTERS) break;
    keptLetters -= letters;
    pictures.delete(oldest);
    if (variables.has(oldest)) {
      root.style.removeProperty(variables.get(oldest));
      variables.delete(oldest);
    }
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
      return address; // unreadable data
    }
  });

// ---------- SVG

const svgFiles = new Map(); // by the name a script got for one instead of an address
let svgFileCount = 0;
let svgBytes = 0;
const forgetSvgFile = (name) => {
  const file = svgFiles.get(name);
  if (!file) return;
  svgBytes -= sizeOfFile(file);
  svgFiles.delete(name);
};
const nameSvgFile = (file) => {
  const name = `blob:svg-${++svgFileCount}`;
  const size = sizeOfFile(file);
  if (size > MAX_SVG_BYTES) return name; // an unavailable picture, just like a revoked one
  svgBytes += size;
  svgFiles.set(name, file);
  for (const oldest of svgFiles.keys()) {
    if (svgBytes <= MAX_SVG_BYTES && svgFiles.size <= MAX_SVG_FILES) break;
    forgetSvgFile(oldest);
  }
  return name;
};
const isSvg = (address) => SVG_ADDRESS.test(address) || svgFiles.has(address);
const readSvg = (address) => {
  if (svgFiles.has(address)) return svgFiles.get(address);
  const [, head, data] = /^([^,]*),([^]*)$/.exec(address);
  if (/;\s*base64\s*$/i.test(head)) return bytesOf(data, true);
  return decodeURIComponent(data.replace(/%(?![\da-f]{2})/gi, '%25')); // people write width="100%"
};

// Loading and the regular ping replies share the paint message queue. Keep it short
// even after the page has loaded so other messages can get through on a slow device.
const MAX_ACTIVE_PAINTS = 16;
const MAX_PENDING_PAINTS = 1024; // active and queued together, even as a script keeps adding images
const queuedPaints = [];
const asked = new Map(); // what the outer frame has not answered yet, by number
let askedCount = 0;
const startPaints = () => {
  while (asked.size < MAX_ACTIVE_PAINTS && queuedPaints.length) {
    const { svg, intrinsic, resolve } = queuedPaints.shift();
    const id = ++askedCount;
    try {
      send('paint', { id, svg, intrinsic });
      asked.set(id, resolve);
    } catch {
      resolve(null);
    }
  }
};
/**
 * An SVG as { pixels, pixelWidth, width, isFluid }: a PNG in a `data:` address and its width, then the width of the SVG.
 * A fluid one names none, so that is the width of its drawing. Null when it is no SVG.
 */
const paintSvg = (svg, intrinsic = false) =>
  new Promise((resolve) => {
    if (queuedPaints.length + asked.size >= MAX_PENDING_PAINTS) return resolve(null);
    queuedPaints.push({ svg, intrinsic, resolve });
    startPaints();
  });
const receivePainted = ({ id, painted }) => {
  const resolve = asked.get(id);
  if (!resolve) return;
  asked.delete(id);
  resolve(painted);
  startPaints();
};

const paintings = new Map(); // promises of the pictures that are not painted yet, by the address of the SVG
const paintPicture = async (address, key, intrinsic) => {
  try {
    const painted = await paintSvg(readSvg(address), intrinsic);
    return painted && keepPicture(key, painted);
  } catch {
    return null; // no SVG
  }
};
const pictureOfSvg = async (address, intrinsic = false) => {
  const key = intrinsic ? `intrinsic:${address}` : address;
  if (pictures.has(key)) return pictures.get(key);
  if (paintings.has(key)) return paintings.get(key);
  const painting = paintPicture(address, key, intrinsic);
  paintings.set(key, painting);
  const picture = await painting;
  paintings.delete(key);
  return picture;
};

// ---------- Where pictures go

const svgOf = new WeakMap(); // the SVG in src of each <img>
const generatedSizes = new WeakSet(); // a script can supply exactly the same size as the SVG
const pendingSets = new WeakMap(); // the latest srcset still being painted for each <img> or <source>
const waitingFor = (image) => {
  const waiting = [];
  const svg = svgOf.get(image);
  if (svg && !svg.isPainted) waiting.push(svg.painting);
  if (pendingSets.has(image)) waiting.push(pendingSets.get(image));
  if (image.parentElement?.localName === 'picture')
    for (let source = image.previousElementSibling; source; source = source.previousElementSibling)
      if (pendingSets.has(source)) waiting.push(pendingSets.get(source));
  return waiting;
};
const removeGeneratedSizes = (image) => {
  if (generatedSizes.delete(image)) removeAttribute(image, 'sizes');
};
const removeSrcset = (image) => {
  removeAttribute(image, 'srcset');
  removeGeneratedSizes(image);
};
const showSvg = async (image, svg) => {
  const picture = await pictureOfSvg(svg.address, !svg.ownsSrcset);
  if (svgOf.get(image) !== svg) return; // it has another picture by now
  svg.isPainted = true;
  svg.picture = picture;
  if (!svg.ownsSrcset) {
    setAttribute(image, 'src', picture?.at ?? svg.address); // the fallback for the visual's own srcset
    return;
  }
  removeSrcset(image);
  if (picture) {
    // `sizes` is how large the picture is by itself.
    if (!picture.isFluid && !image.hasAttribute('sizes')) {
      setAttribute(image, 'sizes', `${picture.width}px`);
      generatedSizes.add(image);
    }
    setAttribute(image, 'srcset', `${picture.at} ${picture.pixelWidth}w`);
  }
  // For what reads or copies it. Last: the browser leaves it alone only beside a width in `srcset`, and otherwise tells
  // the visual of an error, as it should for what is no SVG.
  setAttribute(image, 'src', svg.address);
};
const setPicture = (image, address) => {
  const previous = svgOf.get(image);
  if (isSvg(address)) {
    const ownsSrcset = previous?.ownsSrcset || !image.hasAttribute('srcset');
    const svg = { address, isPainted: false, ownsSrcset };
    svgOf.set(image, svg);
    svg.painting = showSvg(image, svg); // the picture before it stays until then, so that nothing jumps
    return;
  }
  svgOf.delete(image);
  if (previous?.ownsSrcset) removeSrcset(image);
  const isBase64 = /^\s*data:image\/[^,]*;\s*base64,/i.test(address);
  setAttribute(image, 'src', withPixels(isBase64 ? address.replace(/\s/g, '') : address)); // it can have several lines
};

/** Keep selection, media queries and sizes in the browser. A comma inside a URL belongs to it, as in data:. */
const paintSrcset = async (value) => {
  const candidates = [...value.matchAll(/([^,\s]\S*)(?:(?<!,)\s+([^,]*))?/g)];
  const painted = await Promise.all(
    candidates.map(async ([, token, descriptor = '']) => {
      const address = token.replace(/,+$/, '');
      if (address.startsWith('blob:svg-') && !svgFiles.has(address)) return null;
      const intrinsic = !/\d+w\b/.test(descriptor);
      const at = isSvg(address) ? (await pictureOfSvg(address, intrinsic))?.at : withPixels(address);
      return at && `${at} ${descriptor}`.trim();
    }),
  );
  return painted.filter(Boolean).join(', ');
};
const setSrcset = (element, value) => {
  const svg = svgOf.get(element);
  if (svg?.ownsSrcset) {
    svgOf.delete(element);
    removeGeneratedSizes(element);
  }
  pendingSets.delete(element);
  if (/data:image\/svg|blob:svg-/i.test(value)) {
    setAttribute(element, 'srcset', '');
    const painting = paintSrcset(value).then((sources) => {
      if (pendingSets.get(element) !== painting) return;
      pendingSets.delete(element);
      if (!element.hasAttribute('srcset')) return;
      // A failed source leaves the fallback in charge. With no fallback, let the browser report the error.
      if (!sources && element.localName === 'img' && !element.hasAttribute('src') && !svgOf.has(element))
        sources = value;
      setAttribute(element, 'srcset', sources);
    });
    pendingSets.set(element, painting);
  } else setAttribute(element, 'srcset', withPixels(value));
  if (svg?.ownsSrcset) setPicture(element, svg.address);
};

const variables = new Map(); // names of the CSS variables for SVGs, by address
let variableCount = 0;
/** The CSS variable that has the picture of an SVG as soon as it is painted. */
const variableOf = (address) => {
  if (!variables.has(address)) {
    const name = `--svg-${++variableCount}`;
    variables.set(address, name);
    pictureOfSvg(address).then((picture) => {
      if (picture)
        root.style.setProperty(name, `image-set(url("${picture.at}") ${picture.pixelWidth / picture.width}x)`);
      else variables.delete(address);
    });
  }
  return variables.get(address);
};
/** CSS with other addresses for its pictures. */
const withPictures = (css) =>
  withPixels(
    replaceEach(css, SVG_IN_CSS, (url) => {
      const address = addressIn(url);
      return isSvg(address) ? `var(${variableOf(address)}, none)` : url;
    }),
  );

/** Changes through element.style and edits to the text of a style sheet also go through the DOM. */
let styleWatcher;
const updateStyle = (element, inline) => {
  if (!inline && element?.localName !== 'style') return; // the text may already have moved
  const css = inline ? element.getAttribute('style') : element.textContent;
  if (!/data:image|blob:svg-/i.test(css)) return;
  const changed = withPictures(css);
  if (css === changed) return; // don't keep making the same change for unreadable data
  if (inline) setAttribute(element, 'style', changed);
  else element.textContent = changed;
};

const TAKES_PICTURES = /^(?:src|srcset|sizes|style|(?:.*:)?href)$/i;
/** Sets one of these attributes, as a script does. */
const setWithPictures = (element, name, value) => {
  if (element.localName === 'img' && /^src$/i.test(name)) setPicture(element, value);
  else if (/^(img|source)$/.test(element.localName) && /^srcset$/i.test(name)) setSrcset(element, value);
  else if (/^sizes$/i.test(name)) {
    generatedSizes.delete(element);
    setAttribute(element, name, value);
  } else setAttribute(element, name, (/^style$/i.test(name) ? withPictures : withPixels)(value));
};
/** The same for the properties that set them, and what else a script asks an <img> while its SVG is not painted yet. */
const startPictures = () => {
  if (scriptsOn) {
    styleWatcher = new PageObserver((changes) => {
      for (const { type, target } of changes)
        updateStyle(type === 'characterData' ? target.parentElement : target, type === 'attributes');
    });
    styleWatcher.observe(root, { subtree: true, attributeFilter: ['style'] });
  }
  const revoke = URL.revokeObjectURL.bind(URL);
  URL.revokeObjectURL = (value) => {
    const address = toText(value);
    if (svgFiles.has(address)) forgetSvgFile(address);
    else revoke(address);
  };
  for (const [prototype, name] of [
    [HTMLImageElement.prototype, 'srcset'],
    [HTMLImageElement.prototype, 'sizes'],
    [HTMLSourceElement.prototype, 'srcset'],
    [SVGAnimatedString.prototype, 'baseVal'],
  ]) {
    const { set } = Object.getOwnPropertyDescriptor(prototype, name);
    Object.defineProperty(prototype, name, {
      set(value) {
        if (name === 'srcset') setSrcset(this, toText(value));
        else if (name === 'sizes') {
          generatedSizes.delete(this);
          apply(set, this, [value]);
        } else apply(set, this, [withPixels(toText(value))]);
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
        return isComplete(this) && !waitingFor(this).length;
      },
    },
    decode: {
      async value() {
        await Promise.all(waitingFor(this));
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
    if (picture && image.currentSrc === picture.at) {
      if (place.length === 2) place.push(image.naturalWidth, image.naturalHeight);
      if (place.length === 8) for (let n = 0; n < 4; n++) place[n] *= picture.pixelWidth / image.naturalWidth;
    }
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
  if (element.localName === 'style') {
    updateStyle(element, false);
    styleWatcher?.observe(element, { childList: true, characterData: true, subtree: true });
  }
};
