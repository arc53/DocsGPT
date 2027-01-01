// The app's side of a file preview: a viewer of other people, running in a
// sandboxed frame (`docsgpt/file_viewer/frame_src/README.md`). The app never
// acts on what the frame says beyond the events below.

import { baseURL } from '../api/client';
import endpoints from '../api/endpoints';
import {
  frameActionLimit,
  isBehindWindow,
  returnToWindow,
} from '../utils/frameInteraction';
import {
  checkedLink,
  checkedName,
  checkedState,
  type FileFit,
  type FileKind,
  type FileState,
} from './fileMessages';
import type { FileTheme } from './fileTheme';
import { loadResource, loadViewer } from './viewerAssets';

export type { FileFit, FileKind, FileSheet, FileState } from './fileMessages';

const DRAW_LIMIT_MS = 20_000;
const PING_EVERY_MS = 1000;
// Long: a slow phone lays out a large page or sheet in one go.
const SILENT_AFTER_MS = 10_000;
const HANGS_AFTER_MS = 5000;
const PROCESS_LIFE_MS = 11_000;
const MESSAGES_PER_SECOND = 200;
const MAX_NEEDS = 300; // a PDF can use many character maps, but not more
// In ten seconds: more than a reader needs.
const MAX_FOCUS_TAKEN = 3;
const MAX_WINDOWS_OPENED = 5;
const COUNTED_MS = 10_000;
const SAME_MOMENT_MS = 100;
const FOCUS_WAIT_MS = 60;
const TYPING_MS = 1000; // nobody who typed in this time means to leave the field
const PRESS_COUNTS_MS = 5000; // how long browsers keep in mind that the reader pressed something

export type FileEvent =
  /** The first page can be seen. */
  | { type: 'drawn' }
  | { type: 'state'; state: FileState }
  /**
   * The frame is gone. `slow`: nothing was drawn in 20 seconds, or the viewer
   * couldn't be loaded. `crashed`: it stopped answering or misbehaved.
   */
  | { type: 'failed'; reason: 'password' | 'damaged' | 'crashed' | 'slow' }
  /** An http, https or mailto address. Ask the reader before opening it. */
  | { type: 'link'; url: string }
  /** The reader pressed one of the app's own keys in the file. */
  | { type: 'key'; key: 'Escape' | 'Search' }
  /** The reader pressed in the file: open menus should close. */
  | { type: 'pressed' };

type Failure = Extract<FileEvent, { type: 'failed' }>['reason'];
const FAILURES: unknown[] = ['password', 'damaged', 'crashed', 'slow'];

export type FileHostOptions = {
  kind: FileKind;
  name: string;
  /** Moved to the frame: the caller must not use it afterwards. */
  bytes: ArrayBuffer;
  /** The frame's name for screen readers. */
  title: string;
  theme: FileTheme;
  fit: FileFit;
  onEvent: (event: FileEvent) => void;
};

type FrameMessage = Record<string, unknown>;

const now = () => performance.now();

/**
 * Chrome keeps the process of a frame that hangs for 10 seconds after the frame
 * is gone, and would run the next file in it. Set for that time.
 */
let processEnds: Promise<void> | null = null;

/** Shows one file in `box`, in a frame of its own. It starts at once. */
export class FileHost {
  private readonly frame = document.createElement('iframe');
  private readonly gone = new AbortController();
  private readonly viewer: ReturnType<typeof loadViewer>;
  private clock?: number;
  private theme: FileTheme;
  private step: 'starting' | 'loading' | 'opened' | 'drawn' = 'starting';
  /** How long the reader has waited for the current step. */
  private waited = 0;
  private tickedAt = now();
  private answeredAt = now();
  private needs = 0;
  private messages = 0;
  private countSince = now();
  private readonly allowFocusRecovery = frameActionLimit(
    MAX_FOCUS_TAKEN,
    COUNTED_MS,
  );
  /** A link's question and the search share the same limit. */
  private readonly allowWindow = frameActionLimit(
    MAX_WINDOWS_OPENED,
    COUNTED_MS,
  );

  constructor(
    private readonly box: HTMLElement,
    private readonly options: FileHostOptions,
  ) {
    this.theme = options.theme;
    this.viewer = loadViewer(options.kind);
    this.viewer.catch(() => this.fail('slow')); // another try may work

    const { frame } = this;
    frame.setAttribute('sandbox', 'allow-scripts');
    frame.setAttribute(
      'allow',
      "autoplay 'none'; focus-without-user-activation 'none'",
    );
    frame.referrerPolicy = 'no-referrer';
    frame.title = options.title;
    Object.assign(frame.style, {
      display: 'block',
      width: '100%',
      height: '100%',
      border: '0',
      // Hidden until it is drawn. Chrome doesn't draw a frame with `visibility:
      // hidden` at all, and one with no opacity only once a second.
      opacity: '0.01',
      // Must be the same as in the frame, or the browser paints it white.
      colorScheme: this.theme.scheme,
    });
    frame.src = baseURL + endpoints.CONVERSATION.FILE_VIEWER;
    this.listen('message', this.receive);
    this.watchFocus();
    this.watchDrags();
    if (processEnds) void processEnds.then(() => this.start());
    else this.start();
  }

  private start() {
    if (this.isGone) return;
    this.box.append(this.frame);
    void this.frame.offsetHeight; // Firefox: without a layout the frame first reads empty sizes
    this.tickedAt = now();
    this.clock = window.setInterval(() => this.tick(), PING_EVERY_MS);
  }

  setTheme(theme: FileTheme) {
    this.theme = theme;
    this.frame.style.colorScheme = theme.scheme;
    this.post({ type: 'theme', theme });
  }

  zoom(to: 'in' | 'out' | FileFit) {
    this.post({ type: 'zoom', to });
  }

  openSheet(id: string) {
    this.post({ type: 'sheet', id });
  }

  /** Removes the file, its viewer and its worker. */
  destroy() {
    if (this.isGone) return;
    const isOpen = this.step === 'opened' || this.step === 'drawn';
    if (isOpen && now() - this.answeredAt > HANGS_AFTER_MS) {
      processEnds = new Promise<void>((end) => {
        setTimeout(end, PROCESS_LIFE_MS);
      }).then(() => {
        processEnds = null;
      });
    }
    this.gone.abort();
    clearInterval(this.clock);
    this.frame.remove();
  }

  private get isGone() {
    return this.gone.signal.aborted;
  }

  private fail(reason: Failure) {
    if (this.isGone) return;
    this.destroy();
    this.options.onEvent({ type: 'failed', reason });
  }

  private listen<Type extends keyof WindowEventMap>(
    type: Type,
    act: (event: WindowEventMap[Type]) => void,
    capture = false,
  ) {
    addEventListener(type, act, { capture, signal: this.gone.signal });
  }

  private post(message: FrameMessage, moved: ArrayBuffer[] = []) {
    if (this.step === 'opened' || this.step === 'drawn')
      this.frame.contentWindow?.postMessage(message, '*', moved);
  }

  // ---------- What the frame says

  private readonly receive = (event: MessageEvent) => {
    // Counts what comes from anywhere inside the frame, and reads only what
    // its outer page passes on.
    const outer = this.frame.contentWindow;
    let from = event.source as Window | null;
    while (from && from !== outer && from !== from.parent) from = from.parent;
    if (!from || from !== outer) return;
    if (now() - this.countSince > 1000) {
      this.countSince = now();
      this.messages = 0;
    }
    this.messages += 1;
    if (this.messages > MESSAGES_PER_SECOND) this.fail('crashed');
    else if (event.source === outer && event.data?.file === 1)
      this.handle(event.data);
  };

  private handle(message: FrameMessage) {
    const { kind, onEvent } = this.options;
    switch (message.type) {
      case 'frame':
        void this.open();
        break;
      case 'pong':
        this.answeredAt = now();
        break;
      case 'need':
        void this.answer(checkedName(message.name));
        break;
      case 'drawn':
        if (this.step !== 'opened') break;
        this.step = 'drawn';
        this.answeredAt = now();
        this.frame.style.opacity = '';
        onEvent({ type: 'drawn' });
        break;
      case 'state': {
        const state = checkedState(kind, message.state);
        if (state) onEvent({ type: 'state', state });
        break;
      }
      case 'failed':
        if (FAILURES.includes(message.reason))
          this.fail(message.reason as Failure);
        break;
      case 'link': {
        const url = checkedLink(message.url);
        if (url)
          this.whenFocused(() => {
            // The browser itself says whether the reader has just pressed
            // something. Older ones can't.
            if (navigator.userActivation?.isActive !== false)
              this.openWindow({ type: 'link', url });
          });
        break;
      }
      case 'key':
        if (message.key !== 'Escape' && message.key !== 'Search') break;
        if (!this.hasFocus || isBehindWindow(this.frame)) break;
        if (message.key === 'Search')
          this.openWindow({ type: 'key', key: 'Search' });
        else onEvent({ type: 'key', key: 'Escape' });
        break;
      case 'pressed':
        this.whenFocused(() => onEvent({ type: 'pressed' }));
        break;
    }
  }

  /** Passes on what opens a window of the app. */
  private openWindow(event: FileEvent) {
    if (this.allowWindow()) this.options.onEvent(event);
  }

  private async open() {
    if (this.step !== 'starting') return;
    this.step = 'loading';
    const viewer = await this.viewer.catch(() => null);
    if (!viewer || this.isGone) return;
    this.step = 'opened';
    this.waited = 0;
    this.answeredAt = now();
    const { kind, name, bytes, fit } = this.options;
    const { script, worker } = viewer;
    this.post(
      {
        type: 'open',
        kind,
        name,
        fit,
        theme: this.theme,
        script,
        worker,
        bytes,
      },
      [script, worker, bytes],
    );
  }

  /** Sends a font or data file the viewer asked for by its name. */
  private async answer(name: string | null) {
    this.needs += 1;
    if (!name || this.needs > MAX_NEEDS) return;
    const bytes = await loadResource(name).catch(() => null);
    if (!this.isGone) this.post({ type: 'resource', name, bytes });
  }

  // ---------- Time

  private tick() {
    const passed = now() - this.tickedAt;
    this.tickedAt = now();
    // A page that was itself hidden or asleep can't blame the frame.
    if (document.hidden || passed > PING_EVERY_MS * 2) {
      this.answeredAt = now();
      return;
    }
    this.post({ type: 'ping' });
    if (this.step === 'drawn') {
      if (now() - this.answeredAt > SILENT_AFTER_MS) this.fail('crashed');
      return;
    }
    // How long the viewer takes to download says nothing about the file.
    if (this.step !== 'loading') this.waited += passed;
    if (this.waited >= DRAW_LIMIT_MS) this.fail('slow');
  }

  // ---------- Focus: like visualHost.ts, for one frame

  /** The frame can say that a key was pressed; the browser knows better. */
  private get hasFocus() {
    return document.activeElement === this.frame;
  }

  /** The focus moves into the frame a moment after the reader's press. */
  private whenFocused(act: () => void) {
    if (isBehindWindow(this.frame)) return;
    if (this.hasFocus) act();
    else
      setTimeout(() => {
        if (!this.isGone && this.hasFocus && !isBehindWindow(this.frame)) act();
      }, FOCUS_WAIT_MS);
  }

  /**
   * Only the reader moves the keyboard to the file. So a field that lost it
   * gets it back, unless the reader may have gone to the file. A screen reader
   * moves the focus without a key or a press, so for readers who use no pointer
   * only a field they have just typed in counts. Nobody goes to the file while a
   * window is open in front of it, so then it is given back to whatever had it.
   */
  private watchFocus() {
    let pointer = '';
    let tabbedAt = -Infinity;
    let typedAt = -Infinity;
    let movedAt = -Infinity;
    let pressedAt = -Infinity; // in the app, not in the frame
    let left: { field: EventTarget | null; at: number } | undefined;
    for (const type of ['pointermove', 'pointerdown', 'pointerup'] as const)
      this.listen(
        type,
        (event) => {
          pointer = event.pointerType;
          if (type !== 'pointermove') pressedAt = now();
          else if (pointer === 'mouse') movedAt = now();
        },
        true,
      );
    this.listen(
      'keydown',
      (event) => {
        pressedAt = now();
        if (event.key !== 'Tab') return;
        pointer = '';
        tabbedAt = now();
      },
      true,
    );
    this.listen('input', () => (typedAt = now()), true);
    this.listen('focusout', ({ target }) => {
      left = { field: target, at: now() };
    });

    const mayBePressed = () => {
      const { userActivation } = navigator;
      if (userActivation?.isActive === false) return false;
      // The browser says that something was pressed, and the app saw nothing.
      if (userActivation && now() - pressedAt > PRESS_COUNTS_MS) return true;
      return pointer !== 'mouse' || this.frame.matches(':hover');
    };
    this.listen('blur', () => {
      const field =
        left &&
        now() - left.at < SAME_MOMENT_MS &&
        left.field instanceof HTMLElement
          ? left.field
          : undefined;
      left = undefined;
      const byTab = now() - tabbedAt < SAME_MOMENT_MS;
      const isTyping = now() - typedAt < TYPING_MS && movedAt < typedAt;
      // Firefox tells who has the keyboard now only after the event.
      setTimeout(() => {
        if (!this.isGone && !this.hasFocus) return;
        if (isBehindWindow(this.frame)) {
          this.giveBack(field);
          return;
        }
        if (
          byTab ||
          !(
            field instanceof HTMLTextAreaElement ||
            field instanceof HTMLInputElement
          )
        )
          return;
        if (isTyping) this.giveBack(field);
        else if (pointer && !mayBePressed())
          setTimeout(() => {
            if (!mayBePressed()) this.giveBack(field);
          }, FOCUS_WAIT_MS);
      });
    });
  }

  /** Gives a field or a button the keyboard back that the viewer took. */
  private giveBack(field?: HTMLElement) {
    // With the frame the focus is gone, too.
    if (this.isGone ? document.activeElement !== document.body : !this.hasFocus)
      return;
    if (isBehindWindow(this.frame)) returnToWindow(this.frame, field);
    else field?.focus({ preventScroll: true });
    if (!this.allowFocusRecovery()) this.fail('crashed');
  }

  /**
   * The frame must not take a file dragged over the window: the browser would
   * open it in a new tab.
   */
  private watchDrags() {
    const letPast = (past: boolean) => {
      this.frame.style.pointerEvents = past ? 'none' : '';
    };
    this.listen(
      'dragenter',
      (event) => {
        if (event.dataTransfer?.types.includes('Files')) letPast(true);
      },
      true,
    );
    this.listen('drop', () => letPast(false), true);
    this.listen('dragend', () => letPast(false), true);
    this.listen(
      'dragleave',
      (event) => {
        if (event.relatedTarget === null) letPast(false);
      },
      true,
    );
  }
}
