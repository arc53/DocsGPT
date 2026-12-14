import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';

/** Switch to a picker if the full row of choices would need to scroll.
 * Keep the inert track in flow so its intrinsic width still sizes the host
 * after a collapse. The picker can then give way when there is space again.
 */
export default function FittingTrack({
  children,
  picker,
}: {
  children: ReactNode;
  picker: ReactNode;
}) {
  const container = useRef<HTMLDivElement>(null);
  const pickerHost = useRef<HTMLDivElement>(null);
  const track = useRef<HTMLDivElement>(null);
  const restore = useRef(false);
  const [compact, setCompact] = useState(false);
  useLayoutEffect(() => {
    const row = track.current;
    const host = container.current;
    if (!row || !host || typeof ResizeObserver === 'undefined') return;
    const fit = () => {
      const next = row.scrollWidth > host.clientWidth;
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
    // Radix closes the portal on window resize before ResizeObserver runs.
    // Capture its focus while the trigger still owns the listbox.
    if (compact) window.addEventListener('resize', fit, true);
    fit();
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', fit, true);
    };
  }, [compact]);
  useLayoutEffect(() => {
    if (!restore.current) return;
    restore.current = false;
    const next = compact
      ? pickerHost.current?.querySelector('button')
      : (track.current?.querySelector<HTMLElement>('[data-state=on]') ??
        track.current?.querySelector<HTMLElement>('button[tabindex="0"]'));
    next?.focus();
  }, [compact]);
  return (
    <div ref={container} className="max-w-full min-w-0">
      <div
        className={compact ? 'invisible h-0 overflow-hidden' : undefined}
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
}
