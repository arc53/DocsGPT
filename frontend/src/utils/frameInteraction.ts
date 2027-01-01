/** Count only accepted actions. A refused one never delays the next try. */
export function frameActionLimit(max: number, windowMs: number) {
  let recent: number[] = [];
  return () => {
    const now = performance.now();
    recent = recent.filter((at) => now - at < windowMs);
    if (recent.length >= max) return false;
    recent.push(now);
    return true;
  };
}

/** Native large views and Radix dialogs both put the rest of the page out of reach. */
export function isBehindWindow(element: HTMLElement) {
  const large = document.querySelector('dialog[open]');
  // During a file drag only the frame itself ignores pointer events.
  const box =
    element instanceof HTMLIFrameElement ? element.parentElement : element;
  return (
    (!!large && !large.contains(element)) ||
    !!element.closest('[aria-hidden="true"], [inert]') ||
    (box !== null && getComputedStyle(box).pointerEvents === 'none')
  );
}

/** The reader may have tabbed past the last control, or it may have gone. */
export function returnToWindow(
  frame: HTMLIFrameElement,
  previous?: HTMLElement,
) {
  if (
    previous?.isConnected &&
    !(previous instanceof HTMLIFrameElement) &&
    !isBehindWindow(previous)
  )
    previous.focus({ preventScroll: true });
  if (document.activeElement !== frame) return;
  const dialogs = document.querySelectorAll<HTMLElement>(
    'dialog[open], [role="dialog"], [role="alertdialog"]',
  );
  const front = [...dialogs].find((dialog) => !isBehindWindow(dialog));
  front?.focus({ preventScroll: true });
  if (document.activeElement === frame) frame.blur();
}

const SAME_MOMENT_MS = 100;

export type FrameFocus = {
  field?: HTMLElement;
  byTab: boolean;
  touched?: HTMLIFrameElement;
  pointer: string;
  movedAt: number;
  pressedAt: number;
};

/**
 * The app sees Tab and, in some browsers, the pointer crossing the frame's
 * edge. Ignore the events the app dispatches itself to close menus or search.
 * A frame's own 'pressed' message says nothing about who moved the focus.
 */
export function watchFrameFocus(
  check: (focus: FrameFocus) => void,
  signal?: AbortSignal,
) {
  const capture = { capture: true, signal };
  const now = () => performance.now();
  let pointer = '';
  let movedAt = -Infinity;
  let pressedAt = -Infinity;
  let tabbedAt = -Infinity;
  let touch: { frame: HTMLIFrameElement; at: number } | undefined;
  let left: { field: HTMLElement; at: number } | undefined;
  const onPointer = (event: PointerEvent) => {
    if (!event.isTrusted) return;
    if (event.type === 'pointerover' || event.type === 'pointerdown')
      touch =
        event.target instanceof HTMLIFrameElement &&
        (event.pointerType === 'touch' || event.pointerType === 'pen')
          ? { frame: event.target, at: now() }
          : undefined;
    if (event.type === 'pointerover') return;
    pointer = event.pointerType;
    if (event.type !== 'pointermove') pressedAt = now();
    else if (pointer === 'mouse') movedAt = now();
  };
  for (const type of [
    'pointermove',
    'pointerover',
    'pointerdown',
    'pointerup',
  ] as const)
    addEventListener(type, onPointer, capture);
  addEventListener(
    'keydown',
    (event) => {
      if (!event.isTrusted) return;
      pressedAt = now();
      touch = undefined;
      tabbedAt = event.key === 'Tab' ? pressedAt : -Infinity;
      if (event.key === 'Tab') pointer = '';
    },
    capture,
  );
  addEventListener(
    'input',
    () => {
      touch = undefined;
      tabbedAt = -Infinity;
    },
    capture,
  );
  addEventListener(
    'focusout',
    ({ target }) => {
      left =
        target instanceof HTMLElement
          ? { field: target, at: now() }
          : undefined;
    },
    { signal },
  );
  addEventListener(
    'blur',
    () => {
      const at = now();
      const focus = {
        field: left && at - left.at < SAME_MOMENT_MS ? left.field : undefined,
        byTab: at - tabbedAt < SAME_MOMENT_MS,
        touched:
          touch && at - touch.at < SAME_MOMENT_MS ? touch.frame : undefined,
        pointer,
        movedAt,
        pressedAt,
      };
      left = undefined;
      touch = undefined;
      tabbedAt = -Infinity;
      // Firefox tells who has the keyboard only after the event.
      setTimeout(() => check(focus));
    },
    { signal },
  );
}
