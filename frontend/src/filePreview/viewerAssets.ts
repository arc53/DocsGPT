// Loads our copies of the file viewers for the frame that runs them. Here
// they are only bytes: none of this code may run in the app's own page.
//
// The files are in viewers/, packed with gzip. See the README there.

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

async function download(file: string): Promise<ArrayBuffer> {
  const response = await fetch(ADDRESSES.get(file)!);
  if (!response.ok) throw new Error(`${file}: ${response.status}`);
  if (response.headers.get('Content-Type')?.startsWith('text/html')) {
    throw new Error(`${file}: the server sent a page`);
  }
  const data = await response.arrayBuffer();
  // Some servers send a .gz as packed content, and the browser unpacks it.
  const [first, second] = new Uint8Array(data);
  if (first !== 0x1f || second !== 0x8b) return data;
  const unpacked = new Blob([data])
    .stream()
    .pipeThrough(new DecompressionStream('gzip'));
  return new Response(unpacked).arrayBuffer();
}

const loaded = new Map<string, Promise<ArrayBuffer>>();

/** The one copy that stays here. Whoever sends it to a frame has to copy it. */
function load(file: string): Promise<ArrayBuffer> {
  let data = loaded.get(file);
  if (!data) {
    data = download(file);
    loaded.set(file, data);
    data.catch(() => loaded.delete(file));
  }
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
