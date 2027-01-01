// The app's side of a visual: a page a model wrote, running in a sandboxed
// frame (`docsgpt/visuals/frame_src/README.md`). The app never acts on what a
// visual says beyond the events below.

import { baseURL } from '../api/client';
import endpoints from '../api/endpoints';
import { frameActionLimit } from '../utils/frameInteraction';
import {
  frozeLastTime,
  rememberedHeight,
  rememberHeight,
  runBegins,
  runEnds,
  runIsGood,
  runsAreAlive,
} from './visualMemory';
import {
  checkedExport,
  checkedResults,
  checkedSlider,
  cleanHost,
  cleanText,
  followHeight,
  MIN_HEIGHT,
} from './visualMessages';
import { visualTheme, type VisualTheme } from './visualTheme';

const MESSAGES_PER_SECOND = 200;
const MAX_ERRORS = 5;
const MAX_BLOCKED = 10;
const PING_EVERY_MS = 1000;
const SILENT_AFTER_MS = 4000;
const GOOD_START_MS = 3000;
const LOAD_TIMEOUT_MS = 8000;
const FONT_TIMEOUT_MS = 1000;
const EXPORT_TIMEOUT_MS = 5000;
const RELOAD_TRIES = 3;
const MAX_FOCUS_TAKEN = 3;
const FOCUS_WINDOW_MS = 10_000;
const MAX_SEARCHES = 3;
const SEARCH_WINDOW_MS = 3000;
const SAME_MOMENT_MS = 100;

/**
 * What happens in a visual. `message` and `host` come from its own code: show
 * them as plain text.
 */
export type VisualEvent =
  | { type: 'loading' }
  | { type: 'ready' }
  /** It didn't load, or drew nothing. The frame is gone. */
  | { type: 'failed'; reason: 'load' | 'empty' }
  /**
   * The frame is gone. `left`: it tried to go to another address. `loop`,
   * `silent`, `flood`: it held up the browser. `froze`: it held up the tab last
   * time, so it didn't start.
   */
  | {
      type: 'stopped';
      reason: 'left' | 'loop' | 'silent' | 'flood' | 'froze';
    }
  /** A script of the visual failed. */
  | { type: 'error'; message: string }
  /** It wanted something from the internet; `host` is '' when unknown. */
  | { type: 'blocked'; host: string }
  /** A field for a password, card, code or file was removed. */
  | { type: 'field' }
  /** The reader pressed one of the app's own keys in the visual. */
  | { type: 'key'; key: 'Escape' | 'Search' }
  /** The reader clicked in the visual: open menus should close. */
  | { type: 'pressed' }
  /**
   * A slider moves. A finger doesn't give the frame the focus meanwhile, so
   * nothing proves it: only for what does no harm.
   */
  | { type: 'sliding' }
  /** How many charts it has that can be shown as a table and exported. */
  | { type: 'charts'; count: number }
  /**
   * A slider and its number; `slider` tells it from the others. Not `moved`: a
   * change elsewhere in the visual may have set one that the reader moved.
   */
  | {
      type: 'slider';
      slider: number;
      label: string;
      value: string;
      moved: boolean;
    }
  /** All results the visual shows now, after a move or another change. */
  | { type: 'results'; results: { label: string; value: string }[] };

export type VisualOptions = {
  id: string;
  html: string;
  /** The frame's name for screen readers. */
  title: string;
  theme: VisualTheme;
  /** Whether the visual's own scripts may run. Charts work without them. */
  scripts: boolean;
  onEvent: (event: VisualEvent) => void;
};

type FrameMessage = Record<string, unknown>;

/** One started frame and what is known about it. */
type Run = {
  frame: HTMLIFrameElement;
  height: ReturnType<typeof followHeight>;
  /** When the frame said that it is there; 0 before. */
  loadedAt: number;
  /** Whether the visual was sent to it. */
  sent: boolean;
  ready: boolean;
  good: boolean;
  pressed: boolean;
  answeredAt: number;
  pingedAt: number;
  /** When it got the keyboard without the pointer on it, lately. */
  focusTaken: number[];
  allowSearch: () => boolean;
  reportedHeight?: number;
  errors: number;
  blocked: number;
  countSince: number;
  messages: number;
  pings?: number;
  saveHeight?: number;
  loadTimeout?: number;
  observers: IntersectionObserver[];
};

const now = () => performance.now();
const pause = (ms: number) => new Promise((done) => setTimeout(done, ms));

const visuals = new Set<Visual>();
const running = () => [...visuals].filter((visual) => visual.running);

/**
 * Chrome runs the visuals of all tabs in one process apart from the app. When
 * one hangs all are silent, and the process only ends once all its frames are
 * gone, in every tab. So all tabs stop theirs at the same moment.
 */
let otherTabs: BroadcastChannel | undefined;
const stopAll = () => running().forEach((visual) => visual.stop('silent'));

/** Listeners all visuals share, added with the first one. */
function startWatching() {
  if (otherTabs) return;
  otherTabs = new BroadcastChannel('visuals');
  otherTabs.onmessage = stopAll;

  setInterval(
    () => runsAreAlive(running().map((visual) => visual.options.id)),
    1000,
  );
  // A tab that is closed, or put to sleep in the background, didn't freeze.
  const rest = () => running().forEach((visual) => visual.rest());
  addEventListener('pagehide', rest);
  document.addEventListener('visibilitychange', () =>
    document.hidden ? rest() : running().forEach((visual) => visual.resume()),
  );

  // The field that a frame took the keyboard from. Only for a reader with a
  // mouse: a finger on the frame, the Tab key and a screen reader can also move
  // the focus there, and the app can't tell them from the visual.
  let byMouse = false;
  let tabbedAt = -Infinity;
  let left: { field: EventTarget | null; at: number } | undefined;
  for (const type of ['pointermove', 'pointerdown'] as const)
    addEventListener(
      type,
      (event) => (byMouse = event.pointerType === 'mouse'),
      true,
    );
  addEventListener(
    'keydown',
    (event) => {
      if (event.key !== 'Tab') return;
      byMouse = false;
      tabbedAt = now();
    },
    true,
  );
  addEventListener('focusout', ({ target }) => {
    left = { field: target, at: now() };
  });
  // Firefox tells who has the keyboard now only after the event.
  addEventListener('blur', () => {
    const byTab = now() - tabbedAt < SAME_MOMENT_MS;
    const field = left?.field;
    const lostByMouse =
      byMouse &&
      now() - (left?.at ?? 0) < SAME_MOMENT_MS &&
      (field instanceof HTMLTextAreaElement ||
        field instanceof HTMLInputElement);
    setTimeout(() =>
      running().forEach((visual) =>
        visual.checkFocus(byTab, lostByMouse ? field : undefined),
      ),
    );
  });

  // No frame may take a file dragged over the window: the browser would open
  // it in a new tab.
  const letDragsPast = (past: boolean) =>
    running().forEach((visual) => visual.letPointerPast(past));
  addEventListener(
    'dragenter',
    (event) => {
      if (event.dataTransfer?.types.includes('Files')) letDragsPast(true);
    },
    true,
  );
  addEventListener('drop', () => letDragsPast(false), true);
  addEventListener('dragend', () => letDragsPast(false), true);
  addEventListener(
    'dragleave',
    (event) => {
      if (event.relatedTarget === null) letDragsPast(false);
    },
    true,
  );
}

let fontFile: Promise<ArrayBuffer | null> | undefined;
/**
 * The app's font as bytes. Each frame gets a copy in a message, so its policy
 * needs no address at all, and the PNG of a Mermaid drawing has it inside.
 */
export const loadFont = () =>
  (fontFile ??= fetch('/fonts/Inter-Variable.ttf')
    .then((response) => (response.ok ? response.arrayBuffer() : null))
    .catch(() => null));

/** What scrolls around `element`; null for the page itself. */
function scrollParent(element: HTMLElement): HTMLElement | null {
  for (
    let at = element.parentElement;
    at && at !== document.body;
    at = at.parentElement
  )
    if (/auto|scroll/.test(getComputedStyle(at).overflowY)) return at;
  return null;
}

export class Visual {
  private run: Run | null = null;
  private theme: VisualTheme;
  private exports = 0;
  private exporting?: {
    id: number;
    format: 'csv' | 'png';
    done: (file: string | null) => void;
  };

  /**
   * Shows a visual in `box`. It starts by itself, or tells `stopped` when it
   * froze the tab last time and waits for `reload`.
   */
  constructor(
    private readonly box: HTMLElement,
    readonly options: VisualOptions,
  ) {
    this.theme = options.theme;
    startWatching();
    visuals.add(this);
    if (frozeLastTime(options.id))
      options.onEvent({ type: 'stopped', reason: 'froze' });
    else this.start();
  }

  get running() {
    return this.run !== null;
  }

  setTheme(theme: VisualTheme) {
    this.theme = theme;
    if (!this.run) return;
    this.run.frame.style.colorScheme = theme.scheme;
    this.post({ type: 'theme', theme });
  }

  /** Shows charts as their tables, or as charts again. */
  showAsTable(asTable: boolean) {
    this.post({ type: 'view', asTable });
  }

  /**
   * A chart as CSV text or as the `data:` address of a PNG, or null. A picture
   * is always light: it goes into documents.
   */
  exportChart(format: 'csv' | 'png', chart = 0): Promise<string | null> {
    if (!this.run?.sent) return Promise.resolve(null);
    this.exporting?.done(null);
    return new Promise((resolve) => {
      const timeout = setTimeout(() => done(null), EXPORT_TIMEOUT_MS);
      const done = (file: string | null) => {
        clearTimeout(timeout);
        this.exporting = undefined;
        resolve(file);
      };
      const id = ++this.exports;
      this.exporting = { id, format, done };
      const colors = format === 'png' ? visualTheme('light').vars : undefined;
      this.post({ type: 'export', id, format, chart, colors });
    });
  }

  /**
   * Starts the visual again. After a hang the first new frame often still lands
   * in the dead process, so a frame that doesn't load is replaced.
   */
  async reload() {
    this.end();
    this.start();
    for (let tries = 1; tries < RELOAD_TRIES; tries++) {
      const { run } = this;
      await pause(1200);
      if (!run || this.run !== run || run.loadedAt) return;
      this.end();
      await pause(300);
      if (this.running || !visuals.has(this)) return;
      this.start();
    }
  }

  /** Removes the visual for good. */
  destroy() {
    visuals.delete(this);
    this.end();
  }

  // ---------- For the listeners all visuals share

  /** When the visual last answered; 0 when it hasn't started. */
  get answeredAt() {
    return this.run?.sent ? this.run.answeredAt : 0;
  }

  stop(reason: 'left' | 'loop' | 'silent' | 'flood') {
    this.end();
    this.options.onEvent({ type: 'stopped', reason });
  }

  rest() {
    if (this.run?.sent) runEnds(this.options.id, now() - this.run.loadedAt);
  }

  resume() {
    if (!this.run?.sent) return;
    runBegins(this.options.id);
    runIsGood(this.options.id);
  }

  /**
   * A frame has ways to take the keyboard by itself that nothing in it can
   * prevent. So `field`, which lost it, gets it back, and a visual that takes it
   * again and again is stopped: nobody could write a message.
   */
  checkFocus(byTab: boolean, field?: HTMLElement) {
    const { run } = this;
    if (!run || document.activeElement !== run.frame) return;
    const isBehind = this.isBehindWindow();
    // The reader went there: nothing took the focus.
    if (!isBehind && (byTab || run.frame.matches(':hover'))) return;
    run.focusTaken = [
      ...run.focusTaken.filter((at) => now() - at < FOCUS_WINDOW_MS),
      now(),
    ];
    if (isBehind || run.focusTaken.length > MAX_FOCUS_TAKEN) this.stop('loop');
    field?.focus({ preventScroll: true });
  }

  letPointerPast(past: boolean) {
    if (this.run) this.run.frame.style.pointerEvents = past ? 'none' : '';
  }

  // ---------- One run

  private start() {
    const { box, options, theme } = this;
    const frame = document.createElement('iframe');
    frame.setAttribute('sandbox', 'allow-scripts allow-forms'); // never allow-same-origin
    frame.setAttribute(
      'allow',
      "autoplay 'none'; focus-without-user-activation 'none'",
    );
    frame.setAttribute('loading', 'lazy');
    frame.referrerPolicy = 'no-referrer';
    frame.title = options.title;
    Object.assign(frame.style, {
      display: 'block',
      width: '100%',
      height: `${rememberedHeight(options.id, box.clientWidth) ?? MIN_HEIGHT}px`,
      border: '0',
      visibility: 'hidden',
      // Must be the same as in the frame, or the browser paints it white.
      colorScheme: theme.scheme,
    });
    const run: Run = {
      frame,
      height: followHeight(),
      loadedAt: 0,
      sent: false,
      ready: false,
      good: false,
      pressed: false,
      focusTaken: [],
      allowSearch: frameActionLimit(MAX_SEARCHES, SEARCH_WINDOW_MS),
      answeredAt: now(),
      pingedAt: now(),
      errors: 0,
      blocked: 0,
      countSince: now(),
      messages: 0,
      observers: [],
    };
    this.run = run;
    options.onEvent({ type: 'loading' });
    if (this.run !== run) return; // the listener removed it
    addEventListener('message', this.receive);
    frame.src = baseURL + endpoints.CONVERSATION.VISUAL_FRAME(options.scripts);
    box.append(frame);
    void frame.offsetHeight; // Firefox: without a layout the frame first reads empty colours

    // The time to load counts only while the visual is near the screen: a lazy
    // frame far away hasn't started.
    const loading = new IntersectionObserver(([entry]) => {
      clearTimeout(run.loadTimeout);
      if (!entry.isIntersecting || run.loadedAt) return;
      run.loadTimeout = window.setTimeout(
        () => this.fail('load'),
        LOAD_TIMEOUT_MS,
      );
    });
    // Firefox starts a lazy frame only once it is in view, and the text below
    // jumps then. So start it well before.
    const nearing = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return;
        nearing.disconnect();
        frame.setAttribute('loading', 'eager');
      },
      { root: scrollParent(box), rootMargin: '1200px 0px' },
    );
    run.observers = [loading, nearing];
    run.observers.forEach((observer) => observer.observe(box));
  }

  /** Removes the frame, if there is one, and everything that belongs to it. */
  private end() {
    const { run } = this;
    if (!run) return;
    this.rest();
    this.run = null;
    this.exporting?.done(null);
    clearInterval(run.pings);
    clearTimeout(run.saveHeight);
    clearTimeout(run.loadTimeout);
    run.observers.forEach((observer) => observer.disconnect());
    removeEventListener('message', this.receive);
    run.frame.remove();
  }

  private fail(reason: 'load' | 'empty') {
    this.end();
    this.options.onEvent({ type: 'failed', reason });
  }

  private post(message: FrameMessage) {
    if (this.run?.sent) this.run.frame.contentWindow?.postMessage(message, '*');
  }

  private readonly receive = (event: MessageEvent) => {
    const { run } = this;
    if (!run) return;
    // Counts what comes from anywhere inside the frame, and reads only what the
    // outer page of the frame passes on.
    const outer = run.frame.contentWindow;
    let from = event.source as Window | null;
    while (from && from !== outer && from !== from.parent) from = from.parent;
    if (!from || from !== outer) return;
    if (now() - run.countSince > 1000) {
      run.countSince = now();
      run.messages = 0;
    }
    run.messages += 1;
    if (run.messages > MESSAGES_PER_SECOND) this.stop('flood');
    else if (event.source === outer && event.data?.visual === 1)
      this.handle(run, event.data);
  };

  private handle(run: Run, message: FrameMessage) {
    const { onEvent } = this.options;
    switch (message.type) {
      case 'frame':
        void this.send(run);
        break;
      case 'size':
        if (!Number.isFinite(message.height)) break;
        run.reportedHeight = message.height as number;
        if (run.ready) this.applyHeight(run);
        break;
      case 'ready':
        if (run.ready) break;
        if (message.empty) {
          this.fail('empty');
          break;
        }
        run.ready = true;
        this.applyHeight(run);
        // Height, colours and font are all there: one paint, no jump.
        run.frame.style.visibility = 'visible';
        onEvent({ type: 'ready' });
        break;
      case 'pong':
        run.answeredAt = now();
        if (!run.good && now() - run.loadedAt > GOOD_START_MS) {
          run.good = true;
          runIsGood(this.options.id);
        }
        break;
      case 'error':
        if (++run.errors <= MAX_ERRORS)
          onEvent({ type: 'error', message: cleanText(message.message) });
        break;
      case 'blocked':
        if (++run.blocked > MAX_BLOCKED) break;
        onEvent(
          message.what === 'field'
            ? { type: 'field' }
            : { type: 'blocked', host: cleanHost(message.host) },
        );
        break;
      case 'charts':
        onEvent({
          type: 'charts',
          count: Math.min(100, Number(message.count) || 0),
        });
        break;
      case 'export':
        // Only as the answer to our last question.
        if (this.exporting && this.exporting.id === message.id)
          this.exporting.done(
            checkedExport(this.exporting.format, message.data),
          );
        break;
      case 'stopped':
        this.stop(message.reason === 'left' ? 'left' : 'loop');
        break;
      case 'key': {
        if (!this.hasFocus(run)) break;
        const key = message.key === 'Search' ? 'Search' : 'Escape';
        if (key === 'Search' && !run.allowSearch()) break;
        onEvent({ type: 'key', key });
        break;
      }
      case 'pressed':
        this.whenFocused(run, () => {
          run.pressed = true;
          run.height.pressed();
          onEvent({ type: 'pressed' });
        });
        break;
      case 'sliding':
        onEvent({ type: 'sliding' });
        break;
      case 'slider': {
        const slider = checkedSlider(message);
        const moved = message.moved === true;
        if (slider)
          this.whenFocused(run, () =>
            onEvent({ type: 'slider', ...slider, moved }),
          );
        break;
      }
      case 'results': {
        const results = checkedResults(message);
        // Afterwards it can only say that they changed: those are then gone.
        this.whenFocused(
          run,
          () => onEvent({ type: 'results', results }),
          () => onEvent({ type: 'results', results: [] }),
        );
        break;
      }
    }
  }

  /** Whether a window of the app is open above it: no reader can get to it. */
  private isBehindWindow() {
    const large = document.querySelector('dialog[open]'); // of another visual
    return (
      (!!large && !large.contains(this.box)) ||
      getComputedStyle(this.box).pointerEvents === 'none'
    );
  }

  /** The visual can say that a key was pressed; the browser knows better. */
  private hasFocus(run: Run) {
    return document.activeElement === run.frame && !this.isBehindWindow();
  }

  /** The focus moves into the frame a moment after the reader's press. */
  private whenFocused(run: Run, act: () => void, otherwise = () => {}) {
    if (this.hasFocus(run)) act();
    else
      setTimeout(() => {
        if (this.run !== run) return;
        if (this.hasFocus(run)) act();
        else otherwise();
      }, 60);
  }

  private async send(run: Run) {
    if (run.loadedAt) return;
    run.loadedAt = run.answeredAt = run.pingedAt = now();
    clearTimeout(run.loadTimeout);
    const font = await Promise.race([
      loadFont(),
      pause(FONT_TIMEOUT_MS).then(() => null),
    ]);
    if (this.run !== run) return;
    // In a hidden tab `resume` does this: the browser may stop such a tab.
    if (!document.hidden) runBegins(this.options.id);
    run.sent = true;
    this.post({
      type: 'start',
      html: this.options.html,
      theme: this.theme,
      lang: document.documentElement.lang,
      font,
    });
    run.pings = window.setInterval(() => this.ping(run), PING_EVERY_MS);
  }

  private ping(run: Run) {
    // A page that was itself asleep can't blame the frame.
    if (now() - run.pingedAt > PING_EVERY_MS * 2 || document.hidden)
      run.answeredAt = now();
    run.pingedAt = now();
    if (now() - run.answeredAt <= SILENT_AFTER_MS) {
      this.post({ type: 'ping' });
      return;
    }
    const othersAnswer = running().some(
      (other) => other.answeredAt > run.answeredAt + PING_EVERY_MS * 2,
    );
    if (othersAnswer) {
      this.stop('left'); // only this one is gone
      return;
    }
    otherTabs?.postMessage('stop');
    stopAll();
  }

  private applyHeight(run: Run) {
    if (run.reportedHeight === undefined) return;
    const height = run.height.next(run.reportedHeight, now());
    run.frame.style.height = `${height}px`;
    clearTimeout(run.saveHeight);
    // What the reader opened or typed isn't how the visual starts.
    if (run.pressed) return;
    run.saveHeight = window.setTimeout(
      () => rememberHeight(this.options.id, run.frame.clientWidth, height),
      300,
    );
  }
}
