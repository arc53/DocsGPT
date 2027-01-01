// Small files for the tests, written by hand: the real ones are too large.
// @ts-expect-error -- the app has no Node types
import { Buffer } from 'node:buffer';
// @ts-expect-error -- the app has no Node types
import { deflateRawSync } from 'node:zlib';

type Part = string | Uint8Array;

const MAIN = {
  docx: ['word/document.xml', 'wordprocessingml.document'],
  xlsx: ['xl/workbook.xml', 'spreadsheetml.sheet'],
  pptx: ['ppt/presentation.xml', 'presentationml.presentation'],
} as const;

/**
 * A zip with these parts. `lies` is the unpacked size its lists claim,
 * whatever the parts hold.
 */
export function zip(
  parts: Record<string, Part>,
  { stored = false, lies }: { stored?: boolean; lies?: number } = {},
): ArrayBuffer {
  const files: Uint8Array[] = [];
  const list: Uint8Array[] = [];
  let offset = 0;
  for (const [name, part] of Object.entries(parts)) {
    const plain = Buffer.from(part);
    const packed = stored ? plain : deflateRawSync(plain);
    const file = Buffer.alloc(30);
    file.writeUInt32LE(0x04034b50, 0);
    file.writeUInt16LE(stored ? 0 : 8, 8);
    file.writeUInt32LE(packed.length, 18);
    file.writeUInt32LE(lies ?? plain.length, 22);
    file.writeUInt16LE(Buffer.byteLength(name), 26);
    const entry = Buffer.alloc(46);
    entry.writeUInt32LE(0x02014b50, 0);
    entry.writeUInt16LE(stored ? 0 : 8, 10);
    entry.writeUInt32LE(packed.length, 20);
    entry.writeUInt32LE(lies ?? plain.length, 24);
    entry.writeUInt16LE(Buffer.byteLength(name), 28);
    entry.writeUInt32LE(offset, 42);
    files.push(file, Buffer.from(name), packed);
    list.push(entry, Buffer.from(name));
    offset += file.length + Buffer.byteLength(name) + packed.length;
  }
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(Object.keys(parts).length, 8);
  end.writeUInt16LE(Object.keys(parts).length, 10);
  end.writeUInt32LE(Buffer.concat(list).length, 12);
  end.writeUInt32LE(offset, 16);
  return buffer(Buffer.concat([...files, ...list, end]));
}

/** The parts every Office file has; `more` adds to them or replaces them. */
export function officeParts(
  kind: keyof typeof MAIN,
  more: Record<string, Part> = {},
): Record<string, Part> {
  const [path, type] = MAIN[kind];
  return {
    '[Content_Types].xml': `<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/><Override PartName="/${path}" ContentType="application/vnd.openxmlformats-officedocument.${type}.main+xml"/></Types>`,
    '_rels/.rels': `<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="${path}"/></Relationships>`,
    [path]: '<x/>',
    ...more,
  };
}

/** An old Office container with these streams, as a locked file is one too. */
export function container(streams: string[]): ArrayBuffer {
  const file = Buffer.alloc(512 + 512);
  Buffer.from('d0cf11e0a1b11ae1', 'hex').copy(file);
  ['Root Entry', ...streams].forEach((name, index) => {
    const at = 512 + index * 128;
    file.write(name, at, 'utf16le');
    file.writeUInt16LE((name.length + 1) * 2, at + 64);
    file.writeUInt8(index ? 2 : 5, at + 66);
  });
  return buffer(file);
}

/** A copy of its own: Node's small buffers share one. */
export const buffer = (bytes: Uint8Array | string): ArrayBuffer =>
  new Uint8Array(Buffer.from(bytes)).buffer;
