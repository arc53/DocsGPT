// Which of the four kinds a file is, read from its bytes: a name can say
// anything. And whether it is small enough to open.

import type { FileKind } from './fileMessages';
import { type Pause, readRows, type Row } from './officeList';

/** Why there is no preview, as far as the bytes tell. */
export type Refusal = 'password' | 'damaged' | 'large';

/** `reason` is null for a file of the old Office: nothing is wrong with it. */
export type FileCheck =
  { kind: FileKind } | { kind: null; reason: Refusal | null };

const MB = 1024 * 1024;
export const MAX_FILE_BYTES = 25 * MB;
const MAX_UNPACKED_BYTES = 100 * MB;
/** A large deck has a few hundred. */
const MAX_PARTS = 10_000;
/** The two lists that name the main part: 50 KB for a deck of 800 parts. */
const MAX_LIST_LENGTH = MB;
/** A packed byte holds 1032 at most, so no step unpacks more than 8 MB. */
const STEP_BYTES = 8 * 1024;
/** After so long the page gets its turn. */
const TURN_MS = 8;

const ZIP = [0x50, 0x4b, 0x03, 0x04];
const ZIP_ENTRY = [0x50, 0x4b, 0x01, 0x02];
const ZIP_END = [0x50, 0x4b, 0x05, 0x06];
const ZIP_END_BYTES = 22;
const ZIP_MAX_COMMENT = 0xffff;
const OLD_OFFICE = [0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1];
const PDF_HEADER_WITHIN = 1024;

const MAIN_TYPE =
  /^application\/vnd\.openxmlformats-officedocument\.(.+)\.main\+xml$/;
/** A template and a slide show are the same files under another name. */
const KINDS = new Map<string | undefined, FileKind>([
  ['wordprocessingml.document', 'docx'],
  ['wordprocessingml.template', 'docx'],
  ['spreadsheetml.sheet', 'xlsx'],
  ['spreadsheetml.template', 'xlsx'],
  ['presentationml.presentation', 'pptx'],
  ['presentationml.slideshow', 'pptx'],
  ['presentationml.template', 'pptx'],
]);

/** The file can't be opened, and why. Thrown to leave whatever is under way. */
class Refused extends Error {
  constructor(readonly reason: Refusal) {
    super(reason);
  }
}

/**
 * Reads which kind of file the bytes are and counts what they unpack to. It
 * rejects only when `signal` stops it.
 */
export async function checkFile(
  file: ArrayBuffer,
  signal?: AbortSignal,
): Promise<FileCheck> {
  const bytes = new Uint8Array(file);
  if (bytes.length > MAX_FILE_BYTES) return { kind: null, reason: 'large' };
  if (has(bytes, ZIP, 0)) {
    try {
      return { kind: await officeKind(bytes, signal) };
    } catch (error) {
      signal?.throwIfAborted();
      const reason = error instanceof Refused ? error.reason : 'damaged';
      return { kind: null, reason };
    }
  }
  if (has(bytes, OLD_OFFICE, 0))
    return { kind: null, reason: isLocked(bytes) ? 'password' : null };
  const start = new TextDecoder('latin1').decode(
    bytes.subarray(0, PDF_HEADER_WITHIN),
  );
  return start.includes('%PDF-')
    ? { kind: 'pdf' }
    : { kind: null, reason: 'damaged' };
}

const has = (bytes: Uint8Array, signature: number[], at: number) =>
  signature.every((byte, index) => bytes[at + index] === byte);

/**
 * A file with a password is an old Office container around the locked file.
 * Its list has 128 bytes for each stream, and the name comes first.
 */
function isLocked(bytes: Uint8Array): boolean {
  const name = [...'EncryptedPackage\0'].flatMap((c) => [c.charCodeAt(0), 0]);
  for (let at = 512; at < bytes.length; at += 128)
    if (has(bytes, name, at)) return true;
  return false;
}

// ---------- A zip with an Office file in it

type Part = { packed: Uint8Array<ArrayBuffer>; isPacked: boolean };

async function officeKind(
  bytes: Uint8Array<ArrayBuffer>,
  signal?: AbortSignal,
): Promise<FileKind> {
  const parts = readParts(bytes);
  const pause = pauses(signal);
  const kind = await mainKind(parts, pause);
  if (!kind) throw new Refused('damaged');

  // The parts really are unpacked, piece by piece. Nothing is kept.
  let total = 0;
  for (const part of parts.values())
    for await (const piece of unpack(part, pause)) {
      total += piece.length;
      if (total > MAX_UNPACKED_BYTES) throw new Refused('large');
    }
  return kind;
}

/** Called often, gives the page its turn now and then. */
function pauses(signal?: AbortSignal): Pause {
  let since = performance.now();
  const wait = async () => {
    await nextTask();
    signal?.throwIfAborted();
    since = performance.now();
  };
  return () => (performance.now() - since < TURN_MS ? undefined : wait());
}

/** Not a timer: the browser slows those down in a tab in the background. */
const nextTask = () =>
  new Promise<void>((done) => {
    const { port1, port2 } = new MessageChannel();
    port1.onmessage = () => {
      port1.close();
      done();
    };
    port2.postMessage(null);
  });

/** The parts by name, from the list at the end of the zip. */
function readParts(bytes: Uint8Array<ArrayBuffer>): Map<string, Part> {
  const view = new DataView(bytes.buffer);
  let end = bytes.length - ZIP_END_BYTES;
  const first = Math.max(0, end - ZIP_MAX_COMMENT);
  while (end >= first && !has(bytes, ZIP_END, end)) end -= 1;
  if (end < first) throw new Refused('damaged');

  const parts = new Map<string, Part>();
  let packed = 0;
  const count = view.getUint16(end + 10, true);
  let at = view.getUint32(end + 16, true);
  for (let index = 0; index < count; index++) {
    if (index === MAX_PARTS) throw new Refused('large');
    if (!has(bytes, ZIP_ENTRY, at)) throw new Refused('damaged');
    const method = view.getUint16(at + 10, true);
    const length = view.getUint32(at + 20, true);
    const nameLength = view.getUint16(at + 28, true);
    const file = view.getUint32(at + 42, true);
    const name = new TextDecoder().decode(
      bytes.subarray(at + 46, at + 46 + nameLength),
    );
    const start =
      file +
      30 +
      view.getUint16(file + 26, true) +
      view.getUint16(file + 28, true);
    packed += length;
    // More than the file holds.
    if (
      (method !== 0 && method !== 8) ||
      !has(bytes, ZIP, file) ||
      start + length > bytes.length ||
      packed > bytes.length
    )
      throw new Refused('damaged');
    // Under its number too: a name can be there twice, and both count.
    const key = name.toLowerCase();
    parts.set(parts.has(key) ? `${key}\0${index}` : key, {
      packed: bytes.subarray(start, start + length),
      isPacked: method === 8,
    });
    at +=
      46 +
      nameLength +
      view.getUint16(at + 30, true) +
      view.getUint16(at + 32, true);
  }
  return parts;
}

async function* unpack({ packed, isPacked }: Part, pause: Pause) {
  if (!isPacked) {
    yield packed;
    return;
  }
  let at = 0;
  const reader = new ReadableStream<Uint8Array<ArrayBuffer>>({
    async pull(stream) {
      await pause();
      if (at < packed.length)
        stream.enqueue(packed.subarray(at, (at += STEP_BYTES)));
      else stream.close();
    },
  })
    .pipeThrough(new DecompressionStream('deflate-raw'))
    .getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      await pause();
      yield value;
    }
  } finally {
    void reader.cancel().catch(() => undefined);
  }
}

/** What the zip's own lists say the main part is; undefined for another zip. */
async function mainKind(
  parts: Map<string, Part>,
  pause: Pause,
): Promise<FileKind | undefined> {
  const [types, relations] = await Promise.all([
    readList(parts.get('[content_types].xml'), pause),
    readList(parts.get('_rels/.rels'), pause),
  ]);
  const target = relations
    .find(
      ({ tag, values }) =>
        tag === 'Relationship' &&
        values.get('Type')?.endsWith('/officeDocument'),
    )
    ?.values.get('Target');
  if (!target) return undefined;
  const { pathname } = new URL(target, 'http://zip/');
  // Office packages can keep the URI escapes in the ZIP entry itself. Other
  // writers store literal spaces or Unicode and escape only the override.
  const encoded = pathname.toLowerCase();
  const path = parts.has(encoded.slice(1))
    ? encoded
    : decodeURIComponent(pathname).toLowerCase();
  if (!parts.has(path.slice(1))) return undefined;

  const row =
    types.find(({ tag, values }) => {
      if (tag !== 'Override') return false;
      const name = values.get('PartName')?.toLowerCase();
      return name === path || name === encoded;
    }) ??
    types.find(
      ({ tag, values }) =>
        tag === 'Default' &&
        path.endsWith(`.${values.get('Extension')?.toLowerCase()}`),
    );
  return KINDS.get(row?.values.get('ContentType')?.match(MAIN_TYPE)?.[1]);
}

async function readList(part: Part | undefined, pause: Pause): Promise<Row[]> {
  if (!part) throw new Refused('damaged');
  const text = new TextDecoder();
  let xml = '';
  for await (const piece of unpack(part, pause)) {
    xml += text.decode(piece, { stream: true });
    if (xml.length > MAX_LIST_LENGTH) throw new Refused('large');
  }
  return readRows(xml, pause);
}
