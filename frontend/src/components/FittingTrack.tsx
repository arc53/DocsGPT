import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';

/** Switch to a picker if the full row of choices would need to scroll.
 * Keep the inert track measurable so the picker can give way when there
 * is space again. A standalone track also sizes its own host.
 */
export default function FittingTrack({
  children,
  picker,
  beside,
}: {
  children: ReactNode;
  picker: ReactNode;
  /** Another filter on this row. Its own width is reserved in either mode. */
  beside?: ReactNode;
}) {
  const container = useRef<HTMLDivElement>(null);
  const pickerHost = useRef<HTMLDivElement>(null);
  const group = useRef<HTMLDivElement>(null);
  const neighbor = useRef<HTMLDivElement>(null);
  const track = useRef<HTMLDivElement>(null);
  const restore = useRef(false);
  const paired = Boolean(beside);
  const hasTrack = Boolean(children);
  const [compact, setCompact] = useState(false);
  useLayoutEffect(() => {
    const row = track.current;
    const host = container.current;
    if (!row || !host || typeof ResizeObserver === 'undefined') return;
    const fit = () => {
      // Measure the available row, not the collapsed picker. This lets
      // both filters hug their text instead of stretching across the row.
      let available = host.clientWidth;
      if (group.current && neighbor.current) {
        const width = neighbor.current.offsetWidth;
        const gap = width
          ? parseFloat(getComputedStyle(group.current).columnGap) || 0
          : 0;
        available = group.current.clientWidth - width - gap;
      }
      const next = row.scrollWidth > available;
      if (next !== compact) {
        // Select puts the open listbox in a portal outside the row.
        const menuId = pickerHost.current
          ?.querySelector('[aria-expanded="true"][aria-controls]')
          ?.getAttribute('aria-controls');
        restore.current ||=
          host.contains(document.activeElement) ||
          Boolean(
            menuId &&
            document.getElementById(menuId)?.contains(document.activeElement),
          );
        setCompact(next);
      }
    };
    const observer = new ResizeObserver(fit);
    observer.observe(row);
    observer.observe(host);
    if (group.current) observer.observe(group.current);
    if (neighbor.current) observer.observe(neighbor.current);
    // Radix closes the portal on window resize before ResizeObserver runs.
    // Capture its focus while the trigger still owns the listbox.
    if (compact) window.addEventListener('resize', fit, true);
    fit();
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', fit, true);
    };
  }, [compact, paired, hasTrack]);
  useLayoutEffect(() => {
    if (!restore.current) return;
    restore.current = false;
    const next = compact
      ? pickerHost.current?.querySelector('button')
      : (track.current?.querySelector<HTMLElement>('[data-state=on]') ??
        track.current?.querySelector<HTMLElement>('button[tabindex="0"]'));
    next?.focus();
  }, [compact]);
  const control = hasTrack && (
    <div ref={container} className="max-w-full min-w-0">
      <div
        className={
          compact
            ? paired
              ? 'invisible size-0 overflow-hidden'
              : 'invisible h-0 overflow-hidden'
            : undefined
        }
        inert={compact}
        aria-hidden={compact}
      >
        <div ref={track} className="flex w-max">
          {children}
        </div>
      </div>
      {compact && <div ref={pickerHost}>{picker}</div>}
    </div>
  );
  if (!paired) return control;
  return (
    <div
      ref={group}
      className="grid auto-cols-[minmax(0,max-content)] grid-flow-col items-center gap-3"
    >
      {control}
      <div ref={neighbor} className="min-w-0 empty:hidden">
        {beside}
      </div>
    </div>
  );
}
