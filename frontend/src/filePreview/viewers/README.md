# File viewers

Our own copies of the viewers for file previews, with their fonts and data files. They run in a sandboxed frame. The
app only loads their bytes, with [`viewerAssets.ts`](../viewerAssets.ts), when the first preview opens.

| What                                                                                                      | Version          | Licence                              |
| --------------------------------------------------------------------------------------------------------- | ---------------- | ------------------------------------ |
| [`@p10node/office-engine`](https://www.npmjs.com/package/@p10node/office-engine): Word, Excel, PowerPoint | 0.24.0, patched  | MIT                                  |
| [`pdfjs-dist`](https://www.npmjs.com/package/pdfjs-dist), its cmaps, Foxit fonts and picture decoders     | 6.5.438, patched | Apache-2.0, the data files their own |
| Carlito, for Calibri                                                                                      | 1.104            | OFL-1.1                              |
| Caladea, for Cambria                                                                                      | 1.002            | Apache-2.0                           |
| Liberation Sans, Serif and Mono, for Arial, Times New Roman and Courier New                               | 2.1.5            | OFL-1.1                              |

All licence texts are in [`public/licenses/file-viewers.txt`](../../../public/licenses/file-viewers.txt), which the
built app serves too.

The `.gz` files are made by [`scripts/build-viewers.mjs`](../../../scripts/build-viewers.mjs). Don't edit them. It
holds the addresses, the hashes and every patch. In `frontend/`:

```bash
node scripts/build-viewers.mjs          # make the files
node scripts/build-viewers.mjs --check  # are they the published ones with our patches?
```

## What we change

- **Column widths** ([`columnWidths.js`](columnWidths.js)). A workbook gives them in digits of the font used by
  the Normal style. That font can appear anywhere in the workbook's font list. Column layout and number fitting use
  the same digit width in the grid and in print. For example, Calibri 11 uses 7 px and Arial 12 uses 9 px.
- **The worker inside `office-engine.js`** is taken out: 1.1 MB packed that we'd load twice. The `worker` option is
  needed.
- **PDF.js is a plain script**, not a module: Chromium starts no module worker in a frame without an origin. The API
  is in `globalThis.pdfjsLib`.

## What we leave out

- PDF.js's four Liberation Sans files: an old version under the GPL. `loadResource` gives our own copy for their
  names.
- PDF.js's `.wasm` files: the frame's policy allows no WebAssembly. JPEG 2000 and JBIG2 pictures (most scanned PDFs)
  are decoded by the two `*_nowasm_fallback.js` scripts, which are modules. The colour profile goes with one of the
  `.wasm` files, so it is left out too, and PDF.js converts CMYK colours in its own way.
- QuickJS, which runs the scripts inside a PDF, and all source maps.
- Caladea 1.001 from Google Fonts. Its letters aren't as wide as Cambria's, so lines would break in other places.

## Update

1. Change the version, the address and the hash (`npm view <package>@<version> dist.integrity`) in the script, and run
   it. A patch that doesn't fit exactly one place stops it. When upstream has fixed the column widths, take our patch
   out.
2. Open the same Word, Excel, PowerPoint and PDF files in the old and the new version and compare the pictures. Take
   workbooks in Calibri 11, Arial 11 and Arial 12, with frozen panes, merged cells, pictures and charts, a scanned PDF
   and one without embedded fonts. Open them in the real frame, in Chromium, Firefox and WebKit.
3. Run `npm test`, commit the files and correct the versions above.
