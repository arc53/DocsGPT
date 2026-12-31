import {
  useCallback,
  useLayoutEffect,
  useRef,
  useState,
  type Ref,
} from 'react';

type Options<T> = {
  enabled: boolean;
  onDismiss: () => void;
  dismissible?: boolean;
  longForm?: boolean;
  picker?: boolean;
  /** For a drawing: one stop, as high as the content, which can grow and be zoomed. */
  fitContent?: boolean;
  forwardedRef?: Ref<T>;
};

const field =
  'textarea, [contenteditable="true"], input:not([type]), input:is([type=text],[type=search],[type=email],[type=url],[type=number],[type=tel],[type=password])';
const scrollArea = '[data-sheet-scroll]';
const dragArea = '[data-sheet-drag]';
const idle = { keyboardOpen: false, expanded: false, canExpand: false };

type Stops = { low: number; high: number };

function measureContent(sheet: HTMLElement) {
  // Undo the stop and flex shrink for one layout read. A picker's scroll
  // area may be nested inside Command rather than next to the handle.
  const body = sheet.querySelector<HTMLElement>(scrollArea);
  const scroll = body?.scrollTop ?? 0;
  const { height, maxHeight, transitionProperty } = sheet.style;
  // A measurement during a snap must read the actual content, then
  // resume the transition from the height the user was seeing.
  const currentHeight = height && getComputedStyle(sheet).height;
  const flex = body?.style.flex ?? '';
  sheet.style.transitionProperty = 'none';
  sheet.style.height = 'auto';
  sheet.style.maxHeight = 'none';
  if (body) body.style.flex = 'none';
  const measured = sheet.offsetHeight;
  sheet.style.height = currentHeight;
  sheet.style.maxHeight = maxHeight;
  if (body) body.style.flex = flex;
  if (height) void sheet.offsetHeight;
  if (body) body.scrollTop = scroll;
  sheet.style.transitionProperty = transitionProperty;
  sheet.style.height = height;
  return measured;
}

function revealField() {
  const active = document.activeElement;
  const scroller = active?.closest<HTMLElement>(scrollArea);
  if (!scroller || !active?.matches(field)) return;
  const bounds = scroller.getBoundingClientRect();
  const rect = active.getBoundingClientRect();
  if (rect.bottom > bounds.bottom - 8) {
    scroller.scrollTop += rect.bottom - bounds.bottom + 8;
  } else if (rect.top < bounds.top + 12) {
    scroller.scrollTop -= bounds.top + 12 - rect.top;
  }
}

/**
 * Radix mounts the content in a portal, so the node's lifetime drives the
 * sheet. React owns the handle and footer. Only the element moves per frame.
 */
export function useBottomSheet<T extends HTMLElement = HTMLDivElement>({
  enabled,
  onDismiss,
  dismissible = true,
  longForm = false,
  picker = false,
  fitContent = false,
  forwardedRef,
}: Options<T>) {
  const [sheet, setSheet] = useState<T | null>(null);
  const [state, setState] = useState(idle);
  const latest = useRef({ onDismiss, dismissible });
  const toggle = useRef<() => void>(() => {});
  const ref = useCallback(
    (element: T | null) => {
      setSheet(element);
      if (typeof forwardedRef === 'function') {
        const cleanup = forwardedRef(element);
        if (cleanup)
          return () => {
            setSheet(null);
            cleanup();
          };
      } else if (forwardedRef) {
        forwardedRef.current = element;
      }
    },
    [forwardedRef],
  );

  useLayoutEffect(() => {
    latest.current = { onDismiss, dismissible };
  });

  useLayoutEffect(() => {
    // The keyboard moves the footer into the scroll container. This also
    // runs with reduced motion, when no transitionend event will fire.
    if (state.keyboardOpen) revealField();
  }, [state.keyboardOpen]);

  useLayoutEffect(() => {
    if (!enabled || !sheet) {
      setState(idle);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    const viewport = window.visualViewport;
    const { maxHeight, height, bottom, transform } = sheet.style;
    const stops: Stops = { low: 0, high: 0 };
    let expanded = longForm;
    let keyboardOpen = false;
    let natural = longForm ? Infinity : measureContent(sheet);
    let needsMeasure = false;
    let width = window.innerWidth;

    const settle = (full: boolean) => {
      expanded = full;
      const canExpand = stops.low !== stops.high;
      sheet.style.height = (expanded ? stops.high : stops.low) + 'px';
      sheet.style.transform = '';
      setState((old) =>
        old.keyboardOpen === keyboardOpen &&
        old.expanded === expanded &&
        old.canExpand === canExpand
          ? old
          : { keyboardOpen, expanded, canExpand },
      );
    };

    const layout = () => {
      if (
        sheet.dataset.state === 'closed' ||
        sheet.hasAttribute('data-sheet-dragging')
      )
        return;
      const active = document.activeElement;
      const editing = sheet.contains(active) && active?.matches(field);
      const inset = viewport ? window.innerHeight - viewport.height : 0;
      // Ignore browser chrome and pinch zoom. Keep the footer in place
      // between focusout and the viewport growing back after a button tap.
      keyboardOpen =
        !!(editing || keyboardOpen) &&
        inset > 80 &&
        (viewport?.scale ?? 1) === 1;
      // A drag or the keyboard can outlast a disclosure's transition.
      // Measure once when the sheet can use its natural height again.
      if (needsMeasure && !keyboardOpen) {
        needsMeasure = false;
        const measured = measureContent(sheet);
        natural = picker ? Math.max(natural, measured) : measured;
      }
      const keyboard =
        keyboardOpen && viewport
          ? Math.max(0, Math.round(inset - viewport.offsetTop))
          : 0;
      const cap =
        parseFloat(getComputedStyle(sheet).maxHeight) ||
        window.innerHeight - 48;
      const visible = keyboardOpen ? cap - inset : cap;
      const peek = Math.round(window.innerHeight * 0.66);
      stops.high = Math.max(0, Math.min(natural, visible));
      stops.low =
        fitContent || keyboardOpen || stops.high - peek < 96
          ? stops.high
          : peek;
      sheet.style.bottom = keyboard + 'px';
      settle(expanded || !!editing);
      if (editing) revealField();
    };

    const resize = () => {
      if (window.innerWidth !== width) {
        width = window.innerWidth;
        needsMeasure = !longForm;
      }
      layout();
    };
    const contentChanged = () => {
      if (
        longForm ||
        sheet.dataset.state === 'closed' ||
        (picker &&
          (natural >= window.innerHeight ||
            sheet.querySelector('input')?.value))
      )
        return;
      needsMeasure = true;
      if (!keyboardOpen) layout();
    };
    // Collapsible keeps its children mounted. Its state change is enough
    // with reduced motion, and the final grid size arrives at transitionend.
    const isDisclosure = (target: EventTarget | null) =>
      target instanceof HTMLElement && target.dataset.slot === 'collapsible';
    const observer = new MutationObserver((records) => {
      if (
        records.some((r) => r.type !== 'attributes' || isDisclosure(r.target))
      )
        contentChanged();
    });
    observer.observe(sheet, {
      childList: true,
      subtree: true,
      characterData: true,
      attributeFilter: ['data-state'],
    });

    // A frame in the drawing grows without a change in the page.
    const sizes = new ResizeObserver(contentChanged);
    const content = sheet.querySelector(scrollArea)?.firstElementChild;
    if (fitContent && content) sizes.observe(content);

    layout();
    toggle.current = () => {
      if (stops.high !== stops.low) settle(!expanded);
    };
    sheet.addEventListener('focusin', layout, { signal });
    const transitionEnd = (event: TransitionEvent) => {
      if (
        event.propertyName === 'grid-template-rows' &&
        isDisclosure(event.target)
      ) {
        contentChanged();
        return;
      }
      if (event.target !== sheet) return;
      if (event.propertyName === 'max-height') layout();
      else revealField();
    };
    sheet.addEventListener('transitionend', transitionEnd, { signal });
    window.addEventListener('resize', resize, { signal });
    viewport?.addEventListener('resize', resize, { signal });
    viewport?.addEventListener('scroll', resize, { signal });
    const settleDrag = (full: boolean) => {
      settle(full);
      if (needsMeasure) layout();
    };
    attachDrag(
      sheet,
      stops,
      () => latest.current,
      settleDrag,
      signal,
      fitContent,
    );

    return () => {
      observer.disconnect();
      sizes.disconnect();
      controller.abort();
      toggle.current = () => {};
      Object.assign(sheet.style, { height, maxHeight, bottom, transform });
      delete sheet.dataset.sheetDragging;
      delete sheet.dataset.sheetInteracted;
    };
  }, [enabled, sheet, longForm, picker, fitContent]);

  return { ref, ...state, toggle: () => toggle.current() };
}

type Point = Pick<PointerEvent, 'clientX' | 'clientY'>;
type Gesture = {
  pointerId?: number;
  x: number;
  y: number;
  start: number;
  body: HTMLElement | null;
  scrollTop: number;
  action?: 'sheet' | 'scroll' | 'ignore';
  samples: { y: number; time: number }[];
};

function resistance(distance: number) {
  return 40 * (1 - Math.exp(-distance / 200));
}

function attachDrag(
  sheet: HTMLElement,
  stops: Stops,
  options: () => { dismissible: boolean; onDismiss: () => void },
  settle: (full: boolean) => void,
  signal: AbortSignal,
  isDrawing: boolean,
) {
  let gesture: Gesture | undefined;
  let moved = false;
  const maxHeight = sheet.style.maxHeight;
  const nearestFull = (height: number) =>
    height >= (stops.low + stops.high) / 2;

  function begin(
    target: EventTarget | null,
    point: Point,
    time: number,
    pointer?: PointerEvent,
  ) {
    if (
      gesture ||
      // Zoomed in to a detail, a finger moves the view.
      (isDrawing && (window.visualViewport?.scale ?? 1) > 1.01) ||
      !(target instanceof Element) ||
      sheet.dataset.state === 'closed'
    )
      return;
    moved = false;
    const zone = target.closest<HTMLElement>(dragArea);
    let body = zone ? null : target.closest<HTMLElement>(scrollArea);
    // While typing, the picker and its footer can scroll together, outside
    // the list. Only a pull from the top of both should move the sheet.
    const outer = body?.parentElement?.closest<HTMLElement>(scrollArea);
    if (
      body &&
      outer &&
      (outer.scrollTop > 0 || body.scrollHeight <= body.clientHeight)
    ) {
      body = outer;
    }
    if (zone) {
      const control = target.closest(
        'input,textarea,select,button,a,[role=button]',
      );
      if (!pointer || (control && control !== zone)) return;
      // WebKit skips the tap's click if touch pointerdown is cancelled.
      // The header's touch-action already prevents native vertical panning.
      if (pointer.pointerType === 'mouse') pointer.preventDefault();
    } else if (
      !body ||
      pointer?.pointerType === 'touch' ||
      target.closest('input,textarea,select,[contenteditable=true]') ||
      // A mouse selects this text.
      (pointer && target.closest('[data-sheet-text]'))
    ) {
      return;
    }
    // Capture on the original target so taps still reach buttons in a
    // list and a quick drag outside the sheet cannot lose pointerup.
    if (pointer) target.setPointerCapture?.(pointer.pointerId);
    const rect = sheet.getBoundingClientRect();
    const bottom = parseFloat(getComputedStyle(sheet).bottom) || 0;
    gesture = {
      pointerId: pointer?.pointerId,
      x: point.clientX,
      y: point.clientY,
      start: rect.height
        ? window.innerHeight - bottom - rect.top
        : sheet.offsetHeight,
      body,
      scrollTop: body?.scrollTop ?? 0,
      samples: [{ time, y: point.clientY }],
    };
  }

  function move(g: Gesture, point: Point, event: Event) {
    const dx = point.clientX - g.x;
    const dy = point.clientY - g.y;
    const travel = Math.hypot(dx, dy);
    if (!g.action && travel >= 4) {
      if (Math.abs(dx) > Math.abs(dy)) g.action = 'ignore';
      else if (!g.body || (dy > 0 && g.scrollTop <= 0)) g.action = 'sheet';
      else g.action = 'scroll';
    }
    if (!g.action || g.action === 'ignore') return;
    if (g.action === 'scroll' && g.pointerId == null) return; // Native touch scrolling.
    if (event.cancelable) event.preventDefault();
    if (!moved && travel < 6) return;
    moved = true;
    if (g.action === 'scroll') {
      g.body!.scrollTop = g.scrollTop - dy;
      return;
    }

    const raw = g.start - dy;
    const floor = options().dismissible ? 0 : g.start;
    const { low, high } = stops;
    let position = raw;
    if (raw > high) position = high + resistance(raw - high);
    if (raw < floor) position = floor ? floor - resistance(floor - raw) : 0;
    sheet.dataset.sheetInteracted = '';
    sheet.dataset.sheetDragging = '';
    // Let the top edge travel a little further without lifting the footer.
    if (position > high) sheet.style.maxHeight = high + 40 + 'px';
    sheet.style.height = Math.max(low, position) + 'px';
    sheet.style.transform = 'translateY(' + Math.max(0, low - position) + 'px)';
    g.samples.push({ time: event.timeStamp, y: point.clientY });
    while (event.timeStamp - g.samples[0].time > 80) g.samples.shift();
  }

  function finish(g: Gesture, time: number, cancelled: boolean) {
    gesture = undefined;
    if (!moved || g.action !== 'sheet') return;
    delete sheet.dataset.sheetDragging;
    sheet.style.maxHeight = maxHeight;
    const last = g.samples[g.samples.length - 1];
    const first = g.samples.find((sample) => time - sample.time <= 80);
    const velocity =
      first && time > first.time ? (last.y - first.y) / (time - first.time) : 0;
    const { dismissible, onDismiss } = options();
    const startFull = nearestFull(g.start);
    const position = g.start - (last.y - g.y);
    if (cancelled || (!dismissible && position < g.start)) {
      settle(startFull);
    } else if (velocity <= -0.5) {
      settle(true);
    } else if (velocity >= 0.5 && startFull && stops.low < stops.high) {
      settle(false);
    } else if (
      dismissible &&
      (velocity >= 0.5 || position <= stops.low * 0.6)
    ) {
      onDismiss();
      // A controlled sheet can decline a close, e.g. for unsaved changes.
      queueMicrotask(() => {
        if (!signal.aborted && sheet.dataset.state === 'open')
          settle(startFull);
      });
    } else {
      settle(nearestFull(position));
    }
  }

  function onPointer(event: PointerEvent) {
    if (event.type === 'pointerdown') {
      if (event.button === 0)
        begin(event.target, event, event.timeStamp, event);
    } else if (gesture && gesture.pointerId === event.pointerId) {
      if (event.type === 'pointermove') move(gesture, event, event);
      else finish(gesture, event.timeStamp, event.type !== 'pointerup');
    }
  }
  sheet.addEventListener('pointerdown', onPointer, { signal });
  sheet.addEventListener('pointermove', onPointer, { signal });
  sheet.addEventListener('pointerup', onPointer, { signal });
  sheet.addEventListener('pointercancel', onPointer, { signal });
  sheet.addEventListener('lostpointercapture', onPointer, { signal });

  // The list keeps native scrolling until a pull starts down at its top.
  function onTouch(event: TouchEvent) {
    if (event.type === 'touchstart') {
      if (event.touches.length === 1)
        begin(event.target, event.touches[0], event.timeStamp);
      else if (gesture) finish(gesture, event.timeStamp, true);
    } else if (gesture && gesture.pointerId == null) {
      if (event.type === 'touchmove') move(gesture, event.touches[0], event);
      else finish(gesture, event.timeStamp, event.type === 'touchcancel');
    }
  }
  sheet.addEventListener('touchstart', onTouch, { passive: true, signal });
  sheet.addEventListener('touchmove', onTouch, { passive: false, signal });
  sheet.addEventListener('touchend', onTouch, { signal });
  sheet.addEventListener('touchcancel', onTouch, { signal });

  function cancel(event: Event) {
    if (gesture) finish(gesture, event.timeStamp, true);
  }
  function suppressDragClick(event: MouseEvent) {
    if (moved && event.detail > 0) {
      event.preventDefault();
      event.stopPropagation();
    }
  }
  window.addEventListener('blur', cancel, { signal });
  sheet.addEventListener('click', suppressDragClick, { capture: true, signal });
}
