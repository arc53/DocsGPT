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
| `outer-frame.js` | Makes the inner frame, passes on the messages it knows and drops the rest |
| `inner-frame.js` | Runs first in the inner frame: guards, the page, the scripts, the size |
| `loop-guard.js` | Rewrites loops so that one that never ends can be stopped |
| `charts.js` | Turns `<table data-chart="...">` into a chart, with legend, tooltip, table view, CSV and PNG |
| `chart-data.js`, `chart-drawing.js`, `numbers.js` | What `charts.js` uses |
| `visual.css` | How plain elements look, and the classes the model is told about |

A saved visual runs with today's version of these files. So a chart type, an attribute or a class that the model was
told about must keep working.

## What a visual can do

- Show text, tables, drawings and pictures that are part of its own HTML (`data:`), and run its own scripts. No sound
  or video files.
- Say anything. **What it shows can be false**, and it can look like a message from the app. What a reader copies from
  it can differ from what they see. It can also have an ordinary text field with a misleading label; what is typed
  there stays in the frame.
- Send the app the messages listed in `outer-frame.js`. The app treats them as claims: it checks each value, limits how
  many it takes, and there is no message that opens a page or acts for the reader.

## What it cannot do

| It cannot | What stops it |
| --- | --- |
| Read the app, the chat or the login | The sandbox |
| Load from or send to any address | `Content-Security-Policy`, `Connection-Allowlist`, `X-DNS-Prefetch-Control`; WebRTC and WebTransport are removed; no `<link>`, `<meta>` or nested frame can be made |
| Go to another address, or take the app's page there | `frame-src 'none'` in the outer frame, the sandbox |
| Take the reader back in the history | The history methods are switched off |
| Open a link, a window or a download | The sandbox. Links are shown as text with the address next to it. A video can't go into a window of its own |
| Ask for a password, a card, a code or a file | Such fields are removed, also when a script makes them later |
| Read or fill the clipboard | The clipboard interface is removed. The reader can still copy text |
| Take the keyboard or move the chat by itself | Focus and scrolling wait for the reader's first press in the visual |
| Grow without end, or flood the app | `visualHost.ts` limits the height and the number of messages |
| Hold the browser with a loop | `loop-guard.js` stops it after a second; `visualHost.ts` removes a frame that doesn't answer |

The guards in `inner-frame.js` share a page with the code they guard. They use only what they saved before that code
ran. When you add one, assume that the visual has replaced every method and prototype.

## Known limits

- **A visual can still freeze the tab for some seconds or until it is closed, in Firefox and Safari.** There a frame
  runs in the same process as the app, and the loop guard doesn't see every kind of endless work: a regular expression
  that backtracks for ever, a function that awaits and calls itself, code made from a string, one huge built-in call.
  Chrome and Edge run the frame in a process of its own and stay usable. After a freeze the visual doesn't start by
  itself again.
- **In Firefox a visual can still take the keyboard a few times,** with `location.hash` or `parent.focus()`. What is
  typed there stays in the frame. One that does it again and again is stopped.
- **A visual can give the keyboard to another frame in the chat** that isn't a visual, in every browser.
- **A visual can add steps to the history of the tab** with `location.hash`, so that the reader has to press Back more
  than once.
- **Older browsers have fewer walls.** `Connection-Allowlist` needs Chrome or Edge 152. Trusted Types, which check every
  piece of HTML that a script makes, need Chrome 83, Safari 26 or Firefox 148. Without them a visual made for this
  purpose could let a host name out, which can carry a few words.
- **A DocsGPT shown in a frame of another website:** a visual can post a message to that website's page.

The browser tests in `tests/e2e/visuals` try each of these ways out in Chromium, Firefox and WebKit.
