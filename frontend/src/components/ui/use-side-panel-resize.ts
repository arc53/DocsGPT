import * as React from 'react';

const DEFAULT = 480;
const MIN = 360;
const PAGE_MIN = 400;
const PULL = 96;
const PULL_BACK = 32;

/** What `localStorage` holds: `start` until the edge is dragged, then pixels. */
type Width = { w: number | 'start'; full: boolean };
type Preference = { w: Width['w'] | 'half'; full: boolean };
type StartWidth = 'default' | 'half';

const storageKey = (surface: string) => `docsgpt-side-panel:${surface}`;
const forcedFull = (host: number) => host < MIN + PAGE_MIN;
// Keep failed writes available to other panels sharing the same surface.
const unsavedWidths = new Map<string, Width>();

function readWidth(surface?: string, previous?: Preference): Preference {
  const fallback: Preference = { w: 'start', full: false };
  if (!surface) return fallback;
  const unsaved = unsavedWidths.get(surface);
  if (unsaved) return unsaved;
  try {
    const raw = localStorage.getItem(storageKey(surface));
    if (!raw || raw === 'compact') return fallback;
    // The old half step needs a measured host. The next user action will
    // save its resolved width in pixels, just like a newly dragged width.
    if (raw === 'half') return { w: 'half', full: false };
    if (raw === 'full') return { w: 'start', full: true };
    const { w, full } = JSON.parse(raw);
    const known = w === 'start' || (Number.isFinite(w) && w > 0);
    if (known && typeof full === 'boolean') return { w, full };
  } catch {
    // Keep a mounted panel's preference if storage becomes inaccessible.
    return previous ?? fallback;
  }
  return fallback;
}

// A negative left margin offsets any width beyond the reserved space. The
// overlay can travel to full without squeezing the adjacent page below 400px.
function setWidth(panel: HTMLElement, width: number, space: number) {
  panel.style.setProperty('--panel-width', `${width}px`);
  panel.style.setProperty('--panel-space', `${space}px`);
}

type Dragged = { w: number; full: boolean };
type Drag = {
  id: number;
  startX: number;
  startWidth: number;
  snapped: boolean;
  panel: HTMLElement;
  edge: HTMLElement;
  finish: (next?: Dragged) => void;
};

type ResizeOptions = {
  panelRef: React.RefObject<HTMLElement | null>;
  surface?: string;
  startWidth?: StartWidth;
  atLeast?: 'half';
  open: boolean;
  /** The panel has grown in. */
  settled: boolean;
};

function useSidePanelResize({
  panelRef,
  surface,
  startWidth = 'default',
  atLeast,
  open,
  settled,
}: ResizeOptions) {
  const coverRef = React.useRef<HTMLDivElement>(null);
  const expandRef = React.useRef<HTMLButtonElement>(null);
  const edgeRef = React.useRef<HTMLDivElement>(null);
  const drag = React.useRef<Drag | null>(null);
  const [host, setHost] = React.useState(
    () => globalThis.innerWidth || DEFAULT + PAGE_MIN,
  );
  // Graph stays mounted while Entities can resize the same surface. Read
  // on each open, keeping the previous width during the closing animation.
  const [saved, setSaved] = React.useState(() => ({
    surface,
    open,
    ...readWidth(surface),
  }));
  if (saved.surface !== surface || saved.open !== open) {
    const previous = saved.surface === surface ? saved : undefined;
    const next = !open && previous ? previous : readWidth(surface, previous);
    setSaved({ ...next, surface, open });
  }

  const half = Math.round(host / 2);
  const max = host - PAGE_MIN;
  const forced = forcedFull(host);
  const min = atLeast ? Math.min(half, max) : MIN;
  const clamp = (w: number) => Math.min(max, Math.max(min, Math.round(w)));
  const start = startWidth === 'half' ? Math.max(DEFAULT, half) : DEFAULT;
  const preferred =
    saved.w === 'start' ? start : saved.w === 'half' ? half : saved.w;
  const free = forced ? 0 : clamp(preferred);
  const full = forced || saved.full;
  const width = full ? host : free;

  // A change of host, surface or subview also ends any outstanding capture.
  // Read the host only on resize, never on a pointermove.
  const lastHost = React.useRef(host);
  const isSettled = React.useEffectEvent(() => settled);
  React.useLayoutEffect(() => {
    const panel = panelRef.current;
    const hostChanged = lastHost.current !== host;
    lastHost.current = host;
    if (panel && open) {
      // A resizing window or a closing sidebar changes the host on every
      // frame. A transition restarted that often stands still until the end,
      // so the panel takes these widths at once.
      const follow = hostChanged && isSettled();
      if (follow) panel.style.transition = 'none';
      setWidth(panel, width, free);
      if (follow) {
        void panel.offsetWidth;
        panel.style.transition = '';
      }
    }
    return () => drag.current?.finish();
  }, [open, panelRef, surface, atLeast, host, width, free]);

  React.useLayoutEffect(() => {
    const parent = panelRef.current?.parentElement;
    if (!open || !parent) return;
    const measure = () => {
      const available = parent.clientWidth;
      if (!available) return;
      // Move focus before React removes the resize controls and loses it to body.
      if (forcedFull(available)) {
        const active = document.activeElement;
        if (
          active &&
          (active === edgeRef.current || active === expandRef.current)
        )
          panelRef.current?.focus({ preventScroll: true });
      }
      setHost(available);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(parent);
    return () => observer.disconnect();
  }, [open, panelRef]);

  function save(next: Width) {
    if (!surface) return;
    setSaved({ surface, open, ...next });
    try {
      localStorage.setItem(storageKey(surface), JSON.stringify(next));
      unsavedWidths.delete(surface);
    } catch {
      unsavedWidths.set(surface, next);
    }
  }

  function toggle() {
    // A window clamp or a temporary subview floor must not overwrite the
    // width that should come back when there is room again. The start width
    // stays one, or Expand and back would freeze today's half.
    save({ w: saved.w === 'start' ? 'start' : preferred, full: !full });
  }

  function onKeyDown(event: React.KeyboardEvent) {
    if (drag.current) return;
    const step = event.shiftKey ? 64 : 16;
    const targets: Record<string, number> = {
      ArrowLeft: free + step,
      ArrowRight: free - step,
      Home: min,
      End: max,
    };
    if (event.key === 'Enter') {
      event.preventDefault();
      expandRef.current?.focus();
      toggle();
    } else if (Object.hasOwn(targets, event.key)) {
      event.preventDefault();
      const w = clamp(targets[event.key]);
      if (w !== free) save({ w, full: false });
    }
  }

  function onPointerDown(event: React.PointerEvent<HTMLDivElement>) {
    const panel = panelRef.current;
    const parent = panel?.parentElement;
    const cover = coverRef.current;
    if (!panel || !parent || !cover || event.button !== 0 || drag.current)
      return;
    event.preventDefault();
    const edge = event.currentTarget;
    const id = event.pointerId;
    const startWidth = panel.getBoundingClientRect().width || free;
    edge.setPointerCapture(id);
    parent.dataset.resizingPanel = '';
    panel.dataset.drag = 'free';
    cover.hidden = false;
    setWidth(panel, startWidth, Math.min(startWidth, max));

    const cancel = () => finish();
    const finish = (next?: Dragged) => {
      drag.current = null;
      window.removeEventListener('blur', cancel);
      if (edge.hasPointerCapture(id)) edge.releasePointerCapture(id);
      cover.hidden = true;
      const w = next?.w ?? free;
      setWidth(panel, next?.full ? host : w, w);
      edge.setAttribute('aria-valuenow', String(w));
      // The snap removes the separator. Keep page shortcuts from receiving
      // the next keystroke when the drag started with no other control focused.
      const active = document.activeElement;
      if (next?.full && (active === edge || active === document.body)) {
        panel.focus({ preventScroll: true });
      }
      if (next && (next.full || next.w !== free)) save(next);
      // The canvas can now measure the final page allocation, even if the
      // last pointerup moved further than the preceding pointermove.
      delete parent.dataset.resizingPanel;
      parent.dispatchEvent(new Event('panelresizeend', { bubbles: true }));
      delete panel.dataset.drag;
    };
    drag.current = {
      id,
      startX: event.clientX,
      startWidth,
      snapped: false,
      panel,
      edge,
      finish,
    };
    window.addEventListener('blur', cancel);
  }

  function onPointerMove(event: React.PointerEvent) {
    const d = drag.current;
    if (!d || d.id !== event.pointerId) return;
    const raw = d.startWidth + d.startX - event.clientX;
    const space = clamp(raw);
    const over = Math.max(0, raw - max);
    const snap = d.snapped ? over > PULL - PULL_BACK : over >= PULL;
    if (snap !== d.snapped) {
      d.snapped = snap;
      d.panel.dataset.drag = snap ? 'full' : 'return';
    } else if (!over) {
      d.panel.dataset.drag = 'free';
    }
    // Resistance grows smoothly from one pixel per five of extra pull.
    const give = 40 * (1 - Math.exp(-over / 200));
    setWidth(d.panel, snap ? host : space + give, space);
    d.edge.setAttribute('aria-valuenow', String(space));
    return { w: space, full: snap };
  }

  function onPointerUp(event: React.PointerEvent) {
    const d = drag.current;
    if (!d || d.id !== event.pointerId) return;
    d.finish(event.clientX === d.startX ? undefined : onPointerMove(event));
  }

  function onPointerCancel(event: React.PointerEvent) {
    if (drag.current?.id === event.pointerId) drag.current.finish();
  }

  return {
    width,
    full,
    coverRef,
    expand: forced ? null : { full, toggle, ref: expandRef },
    edge: {
      ref: edgeRef,
      'aria-valuemin': min,
      'aria-valuemax': max,
      'aria-valuenow': free,
      onKeyDown,
      onPointerDown,
      onPointerMove,
      onPointerUp,
      onPointerCancel,
      onLostPointerCapture: onPointerCancel,
      onDoubleClick: () => save({ w: 'start', full: false }),
    },
  };
}

export { useSidePanelResize };
export type { StartWidth };
