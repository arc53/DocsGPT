# The frame a file is shown in

A Word, Excel, PowerPoint or PDF file is shown by a viewer of other people: office-engine or PDF.js. It runs in a closed
frame, apart from the app.

## HTML, SVG and diagrams

`DocumentPreview.tsx` opens `/api/file-viewer?mode=document`. This page uses the visual's outer frame and picture
renderer with `document.js` and `document.css` in the inner frame. It has its own scrolling layout and takes one
document as text. Local links scroll within the file. Web and email links use the same app dialog as Office and PDF.
When the reader doesn't start, the panel offers the file or, for a Mermaid diagram, its source.

## Office and PDF

```
the app ──messages──> /api/file-viewer (outer frame) ──messages──> inner frame ──> worker
fileHost.ts           outer-frame.js                               guards.js, then the viewer
```

- Both frames are sandboxed with nothing but `allow-scripts`.
- The page at `/api/file-viewer` is the same for everybody and holds no user data. `docsgpt/file_viewer/frame.py` builds
  it from the files here and sets its headers. What it shares with the visuals is in `docsgpt/visuals/frame.py`.
- **Everything comes by message,** as bytes: the file, the viewer's two scripts, fonts, PDF.js's data files. The frame
  never gets an address or a token. For a font or a data file the viewer asks by name (`need`), and the app looks the
  name up in a fixed list.
- Each file gets a new frame. Nothing of the last one is left.

| File | What it does |
| --- | --- |
| `outer-frame.js` | Makes the inner frame, passes on the messages it knows and drops the rest. Paints SVG pictures for the viewer |
| `guards.js` | Runs first in the inner frame and leaves the viewer only what it needs |
| `worker-guards.js` | The same in front of the viewer's worker |
| `pictures.js` | Shows the pictures a viewer makes as SVG, like charts, as pixels |
| `inner-frame.js` | Takes the file and the reader's commands, and tells the app what happens |
| `office.js`, `fonts.js` | Word, Excel and PowerPoint with office-engine. Finds out first which fonts a file needs |
| `pdf.js` | PDF with PDF.js: pages, text to select, links |
| `fit.js` | Fitting a page or its text to the panel: only numbers |
| `links.js` | Follows links: a viewer gets a `<file-link>` for each `<a>` |
| `viewer.css` | Our styles, and those PDF.js needs for its text |

The API builds the page once and its reload on save watches only Python files, so restart the API after a change here.

`office.js` and `links.js` lean on class names and selectors of office-engine. Run the browser tests before every update
of a viewer.

## Messages

| From the app | |
| --- | --- |
| `open` | The file, its kind and name, the scripts of its viewer, the theme, the fit. Once |
| `resource` | The bytes of what was asked for with `need`, or null |
| `theme`, `zoom`, `sheet` | What the reader does in the app |
| `ping` | Is somebody there? |

| From the frame | What the app does with it |
| --- | --- |
| `drawn` | Shows the frame. After 20 seconds without it the frame goes |
| `state` | Page, sheets and zoom, plus the original count for a partial preview |
| `failed` | `password`, `damaged`, `crashed` or `slow`. The frame goes |
| `need` | Sends one of our own fonts or data files, at most 300 |
| `link` | Asks the reader before it opens an http, https or mailto address. Only while the frame has the focus |
| `key`, `pressed` | Escape, the shortcut for search, a press: only while the frame has the focus |
| `pong` | Without one for 10 seconds the frame goes |

The app checks every message (`frontend/src/filePreview/fileMessages.ts`) and takes at most 200 a second.
It accepts up to five requests to open search or a link dialog in ten seconds. Extra requests are ignored and the
file stays open. The next press works as soon as the oldest request leaves that interval.

## What the frame gives a file

- **No app, chat, login or other file,** and no network. A link opens only after the app has asked the reader.
- **No scripts of its own.** PDF.js runs no scripts of a PDF. Forms show what is filled in, and can't be changed or sent;
  XFA forms show only the page behind them. An action like "send", "start a program" or "open another file" does nothing.
- **The reader's keyboard only when the reader goes there.** `fileHost.ts` watches over it, and a window of the app in
  front of the file always keeps it.
- **A plain-text clipboard.** What the reader copies arrives as text without its look. Nothing can be pasted, dragged or
  dropped into a file.
- **No WebAssembly.** PDF.js has its decoders for JPEG 2000, JBIG2 and fax pictures as plain scripts too. They are
  slower, but only for such scans. If one can't be loaded, the app hears `failed`: the page would be white.

A frame that hangs, sends too much or doesn't keep to this is removed, and the app offers the download.

When you change `guards.js` or what runs after it, use only what is saved at its top, and prepare what a viewer needs
before the viewer starts. A change to the policy in `frame.py` or to `guards.js` needs a security review.

## Known limits

- **A viewer that hangs takes the tab with it in Firefox and Safari,** where a frame runs in the process of the app. In
  Chrome and Edge the app stays usable and removes the frame. Chrome runs the next file in the same process for ten
  seconds more, so the app waits that long before it opens one. Most of the work is in a worker, which can hang without
  harm.
- **Current browsers protect best:** some of the headers are new, and older browsers don't know them.
- **Tapping a file just after typing** can take a second tap in browsers that don't tell the app where the tap landed.
- **Word files are fitted by us,** because office-engine takes the widest page and one sideways page would make all the
  others small. A file that starts with a sideways page has only office-engine's own fit.
- **SVG is shown only where it is a picture:** charts, small charts in cells, an SVG in a file. A shape filled with a
  pattern has a plain colour here, and one with a gradient from all four sides a round one, or nothing if it is
  see-through. An SVG that holds HTML (`<foreignObject>`) is missing in Chrome, Edge and Safari.
- Office files zoom to 300%. The reader shows the first 5,000 PDF pages or 1,000 sheet tabs and reports the total
  in the bar. Download always returns the original file.
- A PDF page is one picture of at most 16 million pixels. A very large page gets less sharp when it is zoomed in.
- office-engine shows nothing of a Word file with extremely deep tables, and gives up on a few others. We say that such
  a file is damaged.

The browser tests are in `tests/e2e/file-viewer`. Report a weak spot as [`SECURITY.md`](../../../SECURITY.md) says, not in
an issue or a pull request.
