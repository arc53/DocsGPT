#!/usr/bin/env node
// Makes our copies of the file viewers in src/filePreview/viewers/: the two
// viewers, their fonts and data files, and public/licenses/file-viewers.txt.
//
// Everything comes from a pinned release, checked against its hash, and the
// changes that we make are all below in PATCHES. A place that a patch doesn't
// find stops the script. See src/filePreview/viewers/README.md for updates.
//
//   node scripts/build-viewers.mjs          make the files
//   node scripts/build-viewers.mjs --check  exit 1 if a committed file isn't
//                                           the published one with our patches
//
// It needs the network the first time (the downloads stay in
// node_modules/.cache) and isn't part of the build or of CI.

import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gunzipSync, gzipSync } from 'node:zlib';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const VIEWERS = join(ROOT, 'src', 'filePreview', 'viewers');
const LICENSES = join(ROOT, 'public', 'licenses', 'file-viewers.txt');
const CACHE = join(ROOT, 'node_modules', '.cache', 'viewers');

const OFFICE_ENGINE = '0.24.0';
const PDFJS = '6.5.438';
const CARLITO =
  'https://raw.githubusercontent.com/google/fonts/605c9f29dd5770762bd7ee8ea8ac4ae7664b2b7b/ofl/carlito/';

/** What is downloaded. The two npm hashes are the `integrity` that npm lists. */
const SOURCES = {
  'office-engine': {
    url: `https://registry.npmjs.org/@p10node/office-engine/-/office-engine-${OFFICE_ENGINE}.tgz`,
    integrity:
      'sha512-Ee56CMCZk/YUqmdOP3C5QMbpnfodQoXJ78N9EzLLIz5j1skmSfvpxlO0rrU+3yPdl1EtlpVrxiPkI/282NbUhA==',
    archive: true,
  },
  pdfjs: {
    url: `https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-${PDFJS}.tgz`,
    integrity:
      'sha512-vg8Pw1x+AFKy4AMDvhuWl5cOYV8d698UoEANoFFhc79hqXDnZQqnOXoxw3HG907WHOg1JYOvLhP756boddFxpA==',
    archive: true,
  },
  liberation: {
    url: 'https://github.com/liberationfonts/liberation-fonts/files/7261482/liberation-fonts-ttf-2.1.5.tar.gz',
    integrity:
      'sha512-ufF4+uQ8khS6beNsbaYT/PWb2YCEBYr6qpFR0A8kBpQrw2BDC+Co816mtVKRRu7zccfPdb3XkQQD1EklT5Q/7Q==',
    archive: true,
  },
  // Chrome OS's release, 1.002. Google Fonts has 1.001, whose letters aren't
  // as wide as Cambria's: lines would break in other places.
  caladea: {
    url: 'https://commondatastorage.googleapis.com/chromeos-localmirror/distfiles/crosextrafonts-20130214.tar.gz',
    integrity:
      'sha512-cfPPz77DPYUmGE3OMvJE8Tsp+Xr/McBglIfycTWtwKTVlQ4Gj4vhAeT9BkmM8QO+aNeB/GERQvBgu8nLC4EnPg==',
    archive: true,
  },
  'Carlito-Regular.ttf': {
    url: `${CARLITO}Carlito-Regular.ttf`,
    integrity:
      'sha512-yB6P3m82iYf2DteIuXZzPWVb52iSLe9DYj2Nh0VyRKGavmNtZnNZXUogK7tL0qZaEo4WHfol8xiXMCkpknaoNg==',
  },
  'Carlito-Bold.ttf': {
    url: `${CARLITO}Carlito-Bold.ttf`,
    integrity:
      'sha512-6Q8lrs8ihhkC/MOzxe+Yoc0XFO+BnwdAVWUc4q2P9OL/qqbhFqChtxGz9WIx+roclLc9u1iH3IwPeYsaU/viBQ==',
  },
  'Carlito-Italic.ttf': {
    url: `${CARLITO}Carlito-Italic.ttf`,
    integrity:
      'sha512-+bLiKA20BQsavArVNXlp58cW3oCmxwBR/98dzyrkRizG8rHfsFnqmiCt13EzyWKyM7mJkRgWXTQ7LrMjmpuETA==',
  },
  'Carlito-BoldItalic.ttf': {
    url: `${CARLITO}Carlito-BoldItalic.ttf`,
    integrity:
      'sha512-+6Wi5Lgp/vNy9uDsJxj4DC4Ua1eAQfjG+q7yaIr7JA5b1Naz4YReckCzL1iWFIxyEFUffsaDunKLyiGTPv9DjQ==',
  },
  'Carlito-OFL.txt': {
    url: `${CARLITO}OFL.txt`,
    integrity:
      'sha512-ZnfhTUaTr1f15wAehL/At9QMg5VTl0my6zhnbnyu4uf3CrZ2d/KZT93uk1e7P6nbsd/B5dZF9RfPTtD8nwIG3g==',
  },
};

const NAME = '[\\w$]+';
const QUOTE = '["`]';

/** A pattern where a space stands for any whitespace, or none. */
const pattern = (parts, ...values) =>
  new RegExp(String.raw(parts, ...values).replaceAll(' ', '\\s*'), 'g');

/**
 * Puts a readable source file of ours into a script, as one object.
 *
 * @param {string} file A file in viewers/ that only has `export function`s.
 * @returns {string} `const <file name> = …`
 */
function inlined(file) {
  const source = readFileSync(join(VIEWERS, file), 'utf8');
  const names = [...source.matchAll(/^export function (\w+)/gm)].map(
    ([, name]) => name,
  );
  const body = source.replace(/^export /gm, '');
  return `const ${file.replace('.js', '')} = (() => {\n${body}return { ${names.join(', ')} };\n})();\n`;
}

/**
 * The columns of a workbook (see viewers/columnWidths.js). Both scripts hold
 * office-engine's reader; only the first one, for the page, draws the grid.
 */
const COLUMN_WIDTHS = [
  {
    name: 'digit of the default font: measure',
    find: pattern`(for \(let ${NAME} of ${NAME}\(${NAME}\((${NAME}), ${QUOTE}numFmts${QUOTE}\), ${QUOTE}numFmt${QUOTE}\)\) ${NAME}\.set\(Number\()`,
    put: 'const normalFont = columnWidths.normalFont($2);$1',
  },
  {
    name: 'default font for the grid and print',
    find: pattern`\[0\]( \?\? \{\}, ${NAME} = \{ fontFamily:)`,
    put: '[normalFont.index]$1',
  },
  {
    name: 'digit of the default font: keep',
    find: pattern`(xfs: ${NAME}, baseFont: ${NAME}) \}`,
    put: '$1,digit:normalFont.digit}',
  },
  {
    name: 'a new sheet',
    find: pattern`(let (${NAME}) = )(new ${NAME})(?:\(\))?( ; this\.sheetsData\.set\(${NAME}, \2\))`,
    put: '$1columnWidths.sheetWidths($3,this)$4',
  },
  {
    name: 'defaultColWidth',
    find: pattern`(this\.d\.defaultColW = Math\.max\(1, Math\.round\(${NAME} \* )7`,
    put: '$1this.d.digit',
  },
  {
    name: 'baseColWidth',
    find: pattern`(this\.d\.defaultColW = )Math\.round\((${NAME}) \* 7 \+ 8\)`,
    put: '$1columnWidths.defaultColumn($2,this.d.digit)',
  },
  {
    name: 'width of a column',
    find: pattern`(this\.d\.defaultColW : Math\.round\(${NAME} \* )7`,
    put: '$1this.d.digit',
  },
  {
    name: 'width of a hidden column',
    find: pattern`(\.prevW = Math\.round\(${NAME} \* )7`,
    put: '$1this.d.digit',
  },
  {
    name: 'CELL("width")',
    find: pattern`((${NAME})\?\.colInfo\.find\([^;]*; return \{[^{}]*width: (${NAME}) \? \3\.w / )7`,
    put: '$1($2.digit??7)',
  },
  {
    name: 'saving a file',
    find: pattern`(this\.d\.defaultColW\) / )7(\)\.toFixed\(4\))`,
    put: '$1(this.d.digit??7)$2',
  },
  {
    name: 'numbers in print',
    find: pattern`(\(await this\.numberWidth\(${QUOTE}0${QUOTE}, (${NAME})\)\)\(${QUOTE}0${QUOTE}\))`,
    put: 'columnWidths.numberDigit($1,$2.font,$2.size)',
  },
];

const banner = (what) =>
  `/*! ${what}, changed by DocsGPT. The changes: frontend/scripts/build-viewers.mjs in https://github.com/arc53/DocsGPT */\n`;

/** A module as a plain script. Strict, as a module is. */
const asScript = (what) => [
  {
    name: 'start of the script',
    find: /^/g,
    put: `${banner(what)}(() => {"use strict";\n`,
  },
  {
    name: 'export',
    find: /export\s*\{[^{}]*\};?\s*$/g,
    put: '})();\n',
  },
];

/** Every change that we make, by the file in viewers/. Each place is there once. */
const PATCHES = {
  'office-engine.js': [
    {
      // The worker again, as text, for pages that don't pass it: 40% of the
      // file. We always pass it.
      name: 'the worker inside',
      find: /(,\w+=|var \w+=)'\/\*! Bundles ECMA-376[^'\\]*(?:\\.[^'\\]*)*'(?=,\w+=typeof self<)/g,
      put: `$1'throw Error("Pass office-engine.worker.js as the worker option")'`,
    },
    ...COLUMN_WIDTHS,
    {
      name: 'numbers in the grid',
      find: /([\w$]+\(`0`,([\w$]+)\))(\?\?7,[\w$]+\))/g,
      put: 'columnWidths.numberDigit($1,$2)$3',
    },
    {
      name: 'our source',
      find: /^(\/\*![^\n]*\*\/\n)(var OfficeEngine=\(function\([\w$]+\)\{)/g,
      put: (_, notice, start) =>
        `${banner(`office-engine ${OFFICE_ENGINE}`)}${notice}${start}\n${inlined('columnWidths.js')}`,
    },
  ],
  'office-engine.worker.js': [
    ...COLUMN_WIDTHS,
    {
      name: 'our source',
      find: /^\/\*![^\n]*\*\/\n/g,
      put: (notice) =>
        `${banner(`office-engine ${OFFICE_ENGINE}`)}${notice}${inlined('columnWidths.js')}`,
    },
  ],
  'pdf.js': [
    {
      // In a branch for Node.
      name: 'import.meta',
      find: /import\.meta\.url/g,
      put: '""',
    },
    ...asScript(`PDF.js ${PDFJS}`),
  ],
  'pdf.worker.js': [
    {
      name: 'import.meta in the JBIG2 decoder',
      find: /(async function JBig2\([^)]*\)\{[^{}]*\{[^{}]*\},[\w$]+=)import\.meta\.url/g,
      put: '$1globalThis.location.href',
    },
    {
      name: 'import.meta in the JPEG 2000 decoder',
      find: /(async function OpenJPEG\([^)]*\)\{[^{}]*)import\.meta\.url/g,
      put: '$1globalThis.location.href',
    },
    ...asScript(`PDF.js ${PDFJS}`),
  ],
};

/**
 * Applies patches to a text.
 *
 * @param {string} text The published file.
 * @param {{ name: string, find: RegExp, put: string | ((...match: string[]) => string) }[]} patches
 *   `put` is what String.prototype.replace takes.
 * @param {string} file Its name, for the message.
 * @returns {string} The patched text.
 * @throws {Error} When a place isn't there exactly once.
 */
function applyPatches(text, patches, file) {
  return patches.reduce((patched, { name, find, put }) => {
    const places = [...patched.matchAll(find)].length;
    if (places !== 1) {
      throw new Error(
        `${file}: the patch "${name}" fits ${places} places instead of one.`,
      );
    }
    return patched.replace(find, put);
  }, text);
}

/**
 * Many small files as one: a line of JSON, { name: [start, length] }, and then
 * the files. A start counts from the end of that line.
 *
 * @param {[string, Buffer][]} files Names and contents.
 * @returns {Buffer} The packed file.
 */
function pack(files) {
  let at = 0;
  const index = files.map(([name, { length }]) => {
    const place = [name, [at, length]];
    at += length;
    return place;
  });
  return Buffer.concat([
    Buffer.from(`${JSON.stringify(Object.fromEntries(index))}\n`),
    ...files.map(([, data]) => data),
  ]);
}

const hashOf = (data) =>
  `sha512-${createHash('sha512').update(data).digest('base64')}`;

/** A download, from the cache if it's there. Its hash is checked either way. */
async function download({ url, integrity }) {
  const cached = join(
    CACHE,
    createHash('sha256').update(integrity).digest('hex'),
  );
  if (existsSync(cached) && hashOf(readFileSync(cached)) === integrity) {
    return cached;
  }
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${url}: ${response.status}`);
  const data = Buffer.from(await response.arrayBuffer());
  const got = hashOf(data);
  if (got !== integrity) {
    throw new Error(`${url} has the hash ${got}, not ${integrity}.`);
  }
  mkdirSync(CACHE, { recursive: true });
  writeFileSync(cached, data);
  return cached;
}

const CUTS = ['Regular', 'Bold', 'Italic', 'BoldItalic'];
const RULE = '='.repeat(80);

/**
 * Makes every file from the downloads.
 *
 * @param {(source: string, path?: string) => Buffer} read Reads a download, or
 *   a file of one that is an archive.
 * @param {(source: string, folder: string) => string[]} list The files in a
 *   folder of an archive.
 * @returns {{ files: Map<string, Buffer>, licenses: string }} The files of
 *   viewers/ before they are packed, and the text of all licences.
 */
function make(read, list) {
  const files = new Map();
  const patched = (name, source, path) =>
    files.set(
      name,
      Buffer.from(
        applyPatches(read(source, path).toString(), PATCHES[name], name),
      ),
    );
  patched('office-engine.js', 'office-engine', 'dist/office-engine.embed.js');
  patched(
    'office-engine.worker.js',
    'office-engine',
    'dist/office-engine.worker.js',
  );
  patched('pdf.js', 'pdfjs', 'build/pdf.min.mjs');
  patched('pdf.worker.js', 'pdfjs', 'build/pdf.worker.min.mjs');

  for (const cut of CUTS) {
    const carlito = `Carlito-${cut}.ttf`;
    files.set(`fonts/${carlito}`, read(carlito));
    const caladea = `Caladea-${cut}.ttf`;
    files.set(`fonts/${caladea}`, read('caladea', caladea));
    for (const kind of ['Sans', 'Serif', 'Mono']) {
      const liberation = `Liberation${kind}-${cut}.ttf`;
      files.set(`fonts/${liberation}`, read('liberation', liberation));
    }
  }

  const dataOf = (folder, keep) =>
    list('pdfjs', folder)
      .filter((name) => keep.test(name))
      .map((name) => [name, read('pdfjs', `${folder}/${name}`)]);
  files.set('pdf/cmaps', pack(dataOf('cmaps', /\.bcmap$/)));
  for (const [folder, keep] of [
    // Not its Liberation Sans, an old one under the GPL: we have our own.
    ['standard_fonts', /^Foxit.*\.pfb$/],
    // The frame's policy allows no WebAssembly, so only the plain scripts.
    ['wasm', /_nowasm_fallback\.js$/],
  ]) {
    for (const [name, data] of dataOf(folder, keep)) {
      files.set(`pdf/${folder}/${name}`, data);
    }
  }

  const texts = [
    [
      `office-engine ${OFFICE_ENGINE}, changed by DocsGPT`,
      read('office-engine', 'LICENSE'),
    ],
    [
      'Software inside office-engine',
      read('office-engine', 'dist/THIRD_PARTY_LICENSES.txt'),
    ],
    [`PDF.js ${PDFJS}, changed by DocsGPT`, read('pdfjs', 'LICENSE')],
    ['Data files of PDF.js: cmaps', read('pdfjs', 'cmaps/LICENSE')],
    [
      'Data files of PDF.js: the Foxit fonts',
      read('pdfjs', 'standard_fonts/LICENSE_FOXIT'),
    ],
    ...list('pdfjs', 'wasm')
      .filter((name) => /^LICENSE_/.test(name) && !/QUICKJS/.test(name))
      .map((name) => [
        `Decoders of PDF.js: ${name.slice('LICENSE_'.length)}`,
        read('pdfjs', `wasm/${name}`),
      ]),
    ['Carlito 1.104', read('Carlito-OFL.txt')],
    ['Liberation Sans, Serif and Mono 2.1.5', read('liberation', 'LICENSE')],
    [
      'Caladea 1.002',
      'Copyright (c) 2012 Huerta Tipografia. Caladea is a trademark of Huerta Tipografia.\n' +
        'Licensed under the Apache License, Version 2.0. Its text is above, under PDF.js.',
    ],
  ];
  const licenses = [
    'The file previews of DocsGPT contain the software, fonts and data files below.\n',
    ...texts.map(
      ([title, text]) =>
        `${RULE}\n${title}\n${RULE}\n\n${String(text)
          .replace(/[ \t]*\r?\n/g, '\n')
          .trim()}\n`,
    ),
  ].join('\n');
  return { files, licenses };
}

/** Downloads and unpacks every source, and makes the files from them. */
async function build() {
  const temp = mkdtempSync(join(tmpdir(), 'viewers-'));
  try {
    const paths = {};
    for (const [name, source] of Object.entries(SOURCES)) {
      paths[name] = await download(source);
      if (!source.archive) continue;
      const folder = join(temp, name);
      mkdirSync(folder);
      execFileSync('tar', [
        '-xzf',
        paths[name],
        '-C',
        folder,
        '--strip-components=1',
      ]);
      paths[name] = folder;
    }
    return make(
      (source, path = '') => readFileSync(join(paths[source], path)),
      (source, folder) => readdirSync(join(paths[source], folder)).sort(),
    );
  } finally {
    rmSync(temp, { recursive: true, force: true });
  }
}

/** gzip -9 without a time or a system in its header. */
function gzip(data) {
  const packed = gzipSync(data, { level: 9 });
  packed[9] = 255;
  return packed;
}

/** What is in a packed file. One with a time in its header isn't ours. */
function gunzip(packed) {
  if (packed.readUInt32LE(4) !== 0) throw new Error('It has a time.');
  return gunzipSync(packed);
}

const packedFiles = () =>
  existsSync(VIEWERS)
    ? readdirSync(VIEWERS, { recursive: true })
        .filter((name) => name.endsWith('.gz'))
        .map((name) => name.split(sep).join('/'))
    : [];

/**
 * Makes the files, or compares the committed ones with them.
 *
 * The contents are compared and not the packed bytes: another build of zlib
 * packs the same content a little differently. For the same reason a file
 * whose content is right is left as it is.
 *
 * @param {{ check: boolean }} options With `check`, nothing is written.
 * @returns {Promise<string[]>} The files that were (or, with `check`, are)
 *   different, by their path in frontend/.
 */
async function run({ check }) {
  const { files, licenses } = await build();
  const different = [];
  const compare = (path, data, read, write) => {
    let same = false;
    try {
      same = read(readFileSync(path)).equals(data);
    } catch {
      // Not there, or not a gzip file.
    }
    if (same) return;
    different.push(relative(ROOT, path));
    if (check) return;
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, write(data));
  };
  const asIs = (data) => data;
  for (const [name, data] of files) {
    compare(join(VIEWERS, `${name}.gz`), data, gunzip, gzip);
  }
  compare(LICENSES, Buffer.from(licenses), asIs, asIs);
  for (const name of packedFiles()) {
    if (files.has(name.slice(0, -'.gz'.length))) continue;
    const path = join(VIEWERS, name);
    different.push(relative(ROOT, path));
    if (!check) rmSync(path);
  }
  return different;
}

const check = process.argv.includes('--check');
const different = await run({ check });
if (check && different.length) {
  console.error(
    `Not the published files with our patches: ${different.join(', ')}. Run "node scripts/build-viewers.mjs" in frontend/.`,
  );
  process.exit(1);
}
console.log(
  different.length
    ? `Changed ${different.join(', ')}.`
    : 'Every file is the published one with our patches.',
);
