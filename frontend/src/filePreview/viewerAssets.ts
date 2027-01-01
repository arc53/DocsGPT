// Loads our copies of the file viewers for the frame that runs them. Here
// they are only bytes: none of this code may run in the app's own page.
//
// The files are in viewers/, packed with gzip. See the README there.

import { withPreviewTimeout } from '../components/useArtifactBytes';
import type { FileKind } from './fileMessages';

/** The address of every file, by its path in viewers/ without `.gz`. */
const ADDRESSES = new Map(
  Object.entries(
    import.meta.glob<string>('./viewers/**/*.gz', {
      query: '?url&no-inline',
      import: 'default',
      eager: true,
    }),
  ).map(([path, url]) => [path.slice('./viewers/'.length, -'.gz'.length), url]),
);

/** All cmaps of PDF.js in one file: a line of JSON says where each of them is. */
const CMAPS = 'pdf/cmaps';

/** What the frame may ask for, and the file that it gets. */
const RESOURCES = new Map<string, string>();
for (const file of ADDRESSES.keys()) {
  const font = /^fonts\/(.+)\.ttf$/.exec(file)?.[1];
  if (font) RESOURCES.set(`font/${font}`, file);
  // PDF.js asks for its own copy, which we don't have.
  if (font?.startsWith('LiberationSans-')) {
    RESOURCES.set(`pdf/standard_fonts/${font}.ttf`, file);
  }
  if (file.startsWith('pdf/') && file !== CMAPS) RESOURCES.set(file, file);
}

async function download(
  file: string,
  signal: AbortSignal,
): Promise<ArrayBuffer> {
  const response = await fetch(ADDRESSES.get(file)!, { signal });
  const isPage = response.headers.get('Content-Type')?.startsWith('text/html');
  if (signal.aborted || !response.ok || isPage) {
    void response.body?.cancel().catch(() => undefined);
    signal.throwIfAborted();
    throw new Error(
      `${file}: ${response.ok ? 'the server sent a page' : response.status}`,
    );
  }
  const data = await response.arrayBuffer();
  signal.throwIfAborted();
  // Some servers send a .gz as packed content, and the browser unpacks it.
  const [first, second] = new Uint8Array(data);
  if (first !== 0x1f || second !== 0x8b) return data;
  const unpacked = new Blob([data])
    .stream()
    .pipeThrough(new DecompressionStream('gzip'), { signal });
  return new Response(unpacked).arrayBuffer();
}

type Asset = { data: Promise<ArrayBuffer>; pending?: AbortController };
const loaded = new Map<string, Asset>();
let viewers = 0;

/** Active frames share downloads. Keep only finished files after the last one leaves. */
export function retainViewerAssets(): () => void {
  viewers++;
  return () => {
    if (--viewers) return;
    for (const [file, asset] of loaded) {
      if (!asset.pending) continue;
      loaded.delete(file);
      asset.pending.abort();
    }
  };
}

/** The one copy that stays here. Whoever sends it to a frame has to copy it. */
function load(file: string): Promise<ArrayBuffer> {
  const cached = loaded.get(file);
  if (cached) return cached.data;
  const pending = new AbortController();
  const data = withPreviewTimeout(
    (signal) => download(file, signal),
    pending.signal,
  );
  const asset: Asset = { data, pending };
  loaded.set(file, asset);
  data.then(
    () => {
      delete asset.pending;
    },
    () => {
      // A new frame may already be downloading this file again.
      if (loaded.get(file) === asset) loaded.delete(file);
    },
  );
  return data;
}

async function loadCmap(name: string): Promise<ArrayBuffer | null> {
  const pack = await load(CMAPS);
  const start = new Uint8Array(pack).indexOf('\n'.charCodeAt(0)) + 1;
  const places: Record<string, [start: number, length: number]> = JSON.parse(
    new TextDecoder().decode(pack.slice(0, start)),
  );
  if (!Object.hasOwn(places, name)) return null;
  const [at, length] = places[name];
  return pack.slice(start + at, start + at + length);
}

/** The viewer's own scripts, unpacked. Fetched once per page load, handed out as copies (a message moves them). */
export async function loadViewer(
  kind: FileKind,
): Promise<{ script: ArrayBuffer; worker: ArrayBuffer }> {
  const viewer = kind === 'pdf' ? 'pdf' : 'office-engine';
  const [script, worker] = await Promise.all([
    load(`${viewer}.js`),
    load(`${viewer}.worker.js`),
  ]);
  return { script: script.slice(0), worker: worker.slice(0) };
}

/**
 * A font or data file by its fixed name, unpacked; null when there is none of
 * that name or it can't be loaded. The name comes from the frame, so it is only
 * ever looked up.
 */
export async function loadResource(name: string): Promise<ArrayBuffer | null> {
  try {
    if (typeof name !== 'string') return null;
    if (name.startsWith(`${CMAPS}/`)) {
      return await loadCmap(name.slice(CMAPS.length + 1));
    }
    const file = RESOURCES.get(name);
    return file ? (await load(file)).slice(0) : null;
  } catch {
    return null;
  }
}
