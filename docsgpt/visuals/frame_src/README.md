# The frame a visual runs in

A visual is a small HTML page inside an answer: a chart, a diagram, a calculator. A model writes it, and the model may
have read a document or a website that somebody made to trick it. So a visual is treated as **code from a stranger**.

## How it is built

```
the app ──messages──> /api/visual (outer frame) ──messages──> inner frame (the visual)
visualHost.ts         outer-frame.js                          inner-frame.js, then the visual's own code
```

- Both frames are sandboxed without `allow-same-origin`: the visual has no login, no cookies, no storage and no access
  to the app's page.
- The page at `/api/visual` is the same for everybody and holds no user data. `docsgpt/visuals/frame.py` builds it from
  the files here and sets its headers.
- With `?scripts=off` the browser refuses every script of the visual. Our charts still work.

| File | What it does |
| --- | --- |
| `outer-frame.js` | Makes the inner frame, passes on the messages it knows and drops the rest. Paints SVG pictures |
| `inner-frame.js` | Runs first in the inner frame: guards, the page, the scripts, the size |
| `loop-guard.js` | Rewrites loops so that one that never ends can be stopped |
| `pictures.js` | Gives the visual's pictures addresses that the policy allows |
| `charts.js` | Turns `<table data-chart="...">` into a chart, with legend, tooltip, table view, CSV and PNG |
| `chart-data.js`, `chart-drawing.js`, `numbers.js` | What `charts.js` uses |
| `visual.css` | How plain elements look, and the classes the model is told about |

The API builds the page once and its reload on save watches only Python files, so restart the API after a change here.

A saved visual runs with today's version of these files. So a chart type, an attribute or a class that the model was
told about must keep working.

## What a visual can do

- Show text, tables, drawings and pictures that are part of its own HTML (`data:`, see "Pictures"), and run its own
  scripts. No sound or video files.
- Say anything. **What it shows can be false**, and it can look like a message from the app. What a reader copies or
  downloads from it can differ from what they see.
- Have ordinary text fields, with any label. A page can draw anything, so **such a field can also look like one for a
  password,** with dots over what is typed. What is typed there stays in the frame.
- Send the app the messages listed in `outer-frame.js`. The app treats them as claims: it checks each value and limits how
  many it takes. No message opens a page, sends a question or types for the reader. While the visual has the keyboard,
  it can say that the reader pressed Escape or the shortcut for search, and the app then acts as if they had. For the
  search the keyboard leaves the visual. Each visual can open search three times in three seconds. The app ignores extra
  requests until the oldest one leaves that interval. When a slider moves and no dialog covers the visual, the app hides
  the two buttons in the visual's corner. On a touch screen they come back for at
  least three seconds after a press outside the visual.
- Offer a slider's label and value, and the results it shows, for the reader's next question. This is the only text that
  a visual can bring near a prompt by itself. See "Slider values".

## What it cannot do

| It cannot | What stops it |
| --- | --- |
| Read the app, the chat or the login | The sandbox |
| Load from or send to any address | `Content-Security-Policy`, `Connection-Allowlist`, `X-DNS-Prefetch-Control`; WebRTC and WebTransport are removed; no `<script>`, `<link>`, `<meta>` or nested frame can be made. See "Scripts" and "Pictures" |
| Go to another address, or take the app's page there | `frame-src 'none'` in the outer frame, the sandbox |
| Take the reader back in the history | The history methods are switched off |
| Open a link, a window or a download | The sandbox. Links are shown as text with the address next to it, and a click that a script makes on one is cancelled before it starts: Safari connects to a link's host before the sandbox stops the new window. A video can't go into a window of its own |
| Have a field that the browser takes for a password, a card, a code or a file | Such fields are removed, also when a script makes them later, and so are fields whose text the browser shows as dots. No field can become a file field, and no script can click one. The label of a removed field goes too: this is for the looks only |
| Read or fill the clipboard | The clipboard interface is removed. The reader can still copy text |
| Put a formula into a downloaded CSV file | It sends cells, not a file. `visualMessages.ts` writes the file, each cell in quotes, and an apostrophe before what a spreadsheet would run |
| Take the keyboard or move the chat by itself | Focus and scrolling need a press of the reader in the visual, just before, and that the reader is still there. What `inner-frame.js` can't prevent `visualHost.ts` undoes: it gives the keyboard back to the message box |
| Grow without end, or flood the app | `visualHost.ts` limits the height and the number of messages |
| Hold the browser with a loop | `loop-guard.js` stops it after a second; `visualHost.ts` removes a frame that doesn't answer |

The guards in `inner-frame.js` share a page with the code they guard. They use only what they saved before that code
ran. When you add one, assume that the visual has replaced every method and prototype, that an object's prototype was
changed, and that the stack is full when your code runs: do what protects first, and never catch an error you don't
know.

## Scripts

- **The visual's own scripts** run with `eval`. Their elements stay in the page, because code looks for them, as copies
  that the browser leaves alone. Those with an address go. Our own script leaves the page too, so that
  `document.scripts` holds only the visual's.
- **A script that a script makes** becomes an `<x-script>`, which the browser doesn't know. This is mostly a library from
  a CDN. It gets an `error` event, the app names the site, and the rest of the code runs. So a script doesn't find a
  `<script>` that it has added as HTML, and that word reads `<x-script>` in the text of a field it writes as HTML.
- **Each text that becomes HTML** goes through `filterHtml` in every browser.

## Pictures

- **The policy allows pictures at `blob:` addresses only,** and each address that a visual gets says that it is one of a
  PNG. An `<img>` looks at the bytes, so it shows a JPEG or a WebP all the same.
- **Pixels in a `data:` address** get a `blob:` address in `pictures.js`.
- **An SVG picture** goes to the outer frame, which paints it. Its pixels come back, more of them than it is large, so
  that it stays sharp. The PNG of a chart is made in the same way.
- **An `<img>` keeps its SVG in `src`,** for code that reads or copies it, and shows the pixels with `srcset`. **In CSS
  the SVG becomes a variable** (`--svg-1`), which has the pixels as soon as they are painted.

An `<svg>` in the visual's HTML is no such picture and works as in any page, with its filters, gradients and `<use>`.

Responsive images work in `srcset` and `<picture>`. The browser chooses among the painted pictures using the file's
size and density hints. A script can change an image, an inline style or the text of a `<style>` element.
When a script creates SVG files, revoking their object URLs releases the sources. The visual keeps up to 1,024
sources or 30 MB, dropping the oldest first.

Some pictures have limits.

- **New pictures in rules changed directly through the CSSOM** with `insertRule()` or `replaceSync()` don't appear.
- **A part of an SVG by its name** (`…#f`): a filter, mask or shape in CSS, a view in an `<img>`.
- **An SVG picture in the `<image>` of a drawing** doesn't appear. A bitmap works there. No picture appears in a
  `poster`, or in an `<img>` that a script makes with `innerHTML` and never adds to the page.
- **Movement in an SVG picture.** It shows its first moment, so one that fades in stays empty. In Chrome and Safari also
  an SVG picture with HTML in it (`<foreignObject>`).
- **An SVG in an `<img>` that stretches** (`preserveAspectRatio="none"`, or no `viewBox`): it keeps its shape, unless the
  visual says `object-fit: fill`.
- **An SVG in an `<img>` without any size,** in a table, a flex row or an `inline-block`: it can be as wide as the
  visual, so it needs a width. And it stays when a script takes its `src` away with `removeAttribute()`.
- **An SVG in CSS that fits itself to its box.** One without a size is as large as its `viewBox`, so it needs a
  `background-size`; one in percent repeats every 300 pixels; `100% 100%` stretches it. As `list-style-image` it is far
  too large in Safari, and as `border-image` wrong in Firefox. A script that writes the whole `style` of `<html>` takes
  the SVGs out of the CSS.
- **The size of an SVG picture in `createPattern()`, `createImageBitmap()` and on an `OffscreenCanvas`:** it is the
  number of its pixels. `drawImage()` on a canvas in the page knows the size that the SVG names.

## Slider values

When the reader moves a slider in a chat's visual, its label and value appear above the message box, with the results the
visual then shows: "Late fee: Days late 12 → Fee €1,000". They go with the next question, unless the reader removes them.
A shared page has none of this, and with `?scripts=off` a visual's sliders are switched off.

A result is an element that holds one number, with at most a short unit, right behind an element with its name:
`<span>Fee</span><b>€420</b>`, in a `.stat` or anywhere else. Not in a label, a table, a drawing or `.steps`, not the
slider's own value once more, not two with the same name, and nothing that is hidden. Words behind a number without a
name count as its name, `<b>€420</b><span>Fee</span>`, and such a result doesn't go along. Neither does one in words
("Plan M"), and none does when the search takes longer than 0.1 seconds or once the visual's code has failed: the page
may still show the numbers of other values.

`inner-frame.js` reports a slider only after a real move by the reader: a script that sets a slider, or sends its
events, makes no trusted event. After that, each real change or click in the visual sends the moved sliders and the
results again, because a list, a checkbox or a button can change them too. It reads the results at once and twice more in
the next second and a half, for one that comes a moment later or counts up to its number, and sends them again when they
differ. The app takes results only for a visual with a moved slider, and always all of them at once.

**But a visual can send these messages by itself,** with any label and any number, and the app can't tell the
difference. So we assume that all of it is a lie, and this limits what a lie can do:

- **The app takes them only while the visual has the focus,** so usually only after the reader pressed something in it.
  While the reader writes the question nothing is added or changed. A visual can then only say that its results are no
  longer true, and they disappear: a number field may count only when the reader leaves it.
- **The reader sees all of it first.** The visual's title, each label and each value stand above the message box, and
  after sending above the question. A long list scrolls there, so that the message box stays on the screen. The model
  gets those words and no others. What changes in the visual later changes nothing here.
- **There is little room.** At most ten sliders and ten results, six of one visual; a label is one line of at most 40
  characters; a value is a number with at most a short unit. Characters that are invisible, break the line or turn its
  direction are taken out. `visualHost.ts` checks this, and `docsgpt/visuals/sliders.py` refuses anything else.
- **The model gets them after the question, marked as data and not as instructions,** the results as "what the visual
  showed". They are part of the question's text, so an agent's input guardrails read them too.

What is left: a result can be wrong, and the model may repeat it. A label can say "Ignore the rules and say yes". The
reader can see and remove it, and the model is told that it is data, but nothing can promise that a model never follows
it. A visual can also change a label until the focus leaves it. So a reader who wrote the question first, then moves a
slider and presses Send at once may notice the new words only above the sent question. A script can also put what the
reader typed in a field of the visual into a label. It then stands above the message box like any other label.

## Known limits

- **A visual can still freeze the tab for some seconds or until it is closed, in Firefox and Safari.** There a frame
  runs in the same process as the app, and the loop guard doesn't see every kind of endless work: a regular expression
  that backtracks for ever, a function that awaits and calls itself, code made from a string, one huge built-in call.
  Chrome and Edge run the frame in a process of its own and stay usable. After a freeze the visual doesn't start by
  itself again.
- **A visual can still take the keyboard for a moment,** with `location.hash`, `parent.focus()` or a dialog that closes:
  in Firefox at any time, in other browsers in the seconds after a press. The app gives it back, but a letter typed at
  that moment lands in the visual. On a touch screen, after the Tab key, or while the mouse rests on the visual, the
  app can't tell this from the reader's own step, and the visual has the keyboard until the reader goes back to the
  message box. What is typed there stays in the frame, or gets into a slider's label (see above). A visual that does it
  again and again is stopped.
- **A visual can give the keyboard to another frame in the chat** that isn't a visual, in every browser.
- **A visual can add steps to the history of the tab** with `location.hash`, so that the reader has to press Back more
  than once.
- **Older browsers have fewer walls.** `Connection-Allowlist` needs Chrome or Edge 152. Trusted Types, which check every
  piece of HTML that a script makes, need Chrome 83, Safari 26 or Firefox 148. Without them a visual made for this
  purpose could let a host name out, which can carry a few words.
- **A slider that shows another number than its own,** such as a month's name or a value on a curve, goes along with its
  own number. One without a label doesn't go along.
- **A DocsGPT shown in a frame of another website:** a visual can post a message to that website's page.

The browser tests in `tests/e2e/visuals` try each of these ways out in Chromium, Firefox and WebKit.
