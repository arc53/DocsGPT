// The page at /api/file-viewer: the outer of the two frames a file is shown in. It makes the inner one, which holds the
// viewer and the file.
//
// It passes on only the types of messages in TO_APP, built again field by field. The app checks what is in them
// (frontend/src/filePreview/fileMessages.ts).
(() => {
  'use strict';
  const INNER_PAGE = `<!doctype html>
<html>
<head>
<meta http-equiv="x-dns-prefetch-control" content="off">
<style>${__STYLE__}</style>
</head>
<body><div id="file"></div><script>${__INNER_SCRIPT__}<\/script></body>
</html>`;

  const TO_APP = {
    pong: () => ({}),
    drawn: () => ({}),
    state: ({ state }) => ({ state }),
    failed: ({ reason }) => ({ reason }),
    need: ({ name }) => ({ name }),
    link: ({ url }) => ({ url }),
    key: ({ key }) => ({ key }),
    pressed: () => ({}),
  };
  const FROM_APP = ['open', 'resource', 'theme', 'zoom', 'sheet', 'ping'];

  // For srcdoc below, and nothing else.
  window.trustedTypes?.createPolicy('default', { createHTML: (html) => (html === INNER_PAGE ? html : null) });
  const frame = document.createElement('iframe');
  frame.setAttribute('sandbox', 'allow-scripts');
  const toApp = (type, data) => parent.postMessage({ file: 1, type, ...data }, '*');

  // The app says all it has to say after we said "frame", but the inner page may still be loading.
  let started = false;
  let waiting = [];
  const toInner = (data) => {
    if (!started) {
      waiting.push(data);
      return;
    }
    const bytes = [data.bytes, data.script, data.worker].filter((part) => part instanceof ArrayBuffer);
    frame.contentWindow.postMessage(data, '*', bytes); // moved, not copied
  };

  /** Paints an SVG for the viewer, which gets only the pixels. */
  const pixelsOf = async ({ svg, width, height }) => {
    const address = URL.createObjectURL(new Blob([svg], { type: 'image/svg+xml' }));
    try {
      const image = new Image();
      image.src = address;
      await image.decode();
      const canvas = document.createElement('canvas');
      canvas.width = width || image.naturalWidth;
      canvas.height = height || image.naturalHeight;
      canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
      // Not toBlob(): Chrome puts that off until it has nothing else to do, for up to a second.
      const bytes = Uint8Array.from(atob(canvas.toDataURL().split(',')[1]), (letter) => letter.charCodeAt(0));
      return new Blob([bytes], { type: 'image/png' });
    } catch {
      return null;
    } finally {
      URL.revokeObjectURL(address);
    }
  };

  // The page loads once. After a second load, or one in which our script didn't run, the file is given up.
  let loads = 0;
  frame.addEventListener('load', () => {
    loads += 1;
    setTimeout(
      () => {
        if (!frame.isConnected || (loads < 2 && started)) return;
        frame.remove();
        toApp('failed', { reason: 'crashed' });
      },
      loads > 1 ? 0 : 500,
    );
  });

  addEventListener('message', ({ source, data }) => {
    if (!frame.isConnected || !data || typeof data.type !== 'string') return;
    if (source === frame.contentWindow) {
      if (data.type === 'started' && !started) {
        started = true;
        waiting.forEach(toInner);
        waiting = [];
      } else if (data.type === 'svg') {
        pixelsOf(data).then((pixels) => toInner({ type: 'pixels', id: data.id, pixels }));
      } else if (Object.hasOwn(TO_APP, data.type)) toApp(data.type, TO_APP[data.type](data));
    } else if (source === parent && FROM_APP.includes(data.type)) {
      if (data.theme) document.documentElement.style.colorScheme = data.theme.scheme;
      toInner(data);
    }
  });
  frame.title = 'File';
  frame.srcdoc = INNER_PAGE;
  document.body.append(frame);
  toApp('frame');
})();
