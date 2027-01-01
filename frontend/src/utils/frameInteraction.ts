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
