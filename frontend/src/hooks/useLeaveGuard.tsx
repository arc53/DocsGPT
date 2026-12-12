import {
  useEffect,
  useRef,
  useState,
  type MouseEvent,
  type ReactNode,
} from 'react';
import {
  type NavigateOptions,
  useLocation,
  useNavigate,
} from 'react-router-dom';

import UnsavedChangesDialog from '../components/UnsavedChangesDialog';

/**
 * How a programmatic exit leaves: the router's options, plus `beforeLeave`,
 * which runs only once leaving is allowed, right before the navigation (a
 * "Try in chat" that clears the chat's selection must not clear it when the
 * reader stays).
 */
export type LeaveOptions = NavigateOptions & { beforeLeave?: () => void };

/** A programmatic exit, a builder's guarded one or the router's. */
export type LeaveTo = (path: string, options?: LeaveOptions) => void;

/**
 * The leave dialog's Save, for a form that can be saved right now.
 * `onSave` rejects to keep the dialog open with `error`; `name` is the
 * saved name the description quotes.
 */
export type LeaveSave = {
  onSave: () => Promise<void>;
  name?: string;
  error?: string | ((reason: unknown) => string);
};

/**
 * Leave now through the router, running `beforeLeave` first.
 *
 * Args:
 *   navigate: The router's navigate.
 *   path: Where to go.
 *   options: The router's options and `beforeLeave`.
 */
export function leaveNow(
  navigate: (path: string, options?: NavigateOptions) => void,
  path: string,
  options: LeaveOptions = {},
): void {
  const { beforeLeave, ...navigateOptions } = options;
  beforeLeave?.();
  navigate(path, navigateOptions);
}

/**
 * Asks before a builder's own exits leave unsaved work: a picker footer's
 * "Go to Tools / Knowledge / Prompts" link and Upload's Browse connectors.
 * With nothing unsaved they go at once; otherwise UnsavedChangesDialog asks
 * "Leave without saving?" with Leave or Cancel, or, given `save`, "Save
 * changes before leaving?", whose Save saves and then goes. A link opened
 * in a new tab
 * (Cmd, Ctrl, Shift or middle click) never asks. The app's router
 * can't block every navigation, so it covers the exits the builder draws;
 * a reload, a closed tab or a typed URL gets the browser's own prompt
 * (`beforeunload`) while something is unsaved, and none once it's saved.
 *
 * Args:
 *   dirty: Whether leaving now would lose changes.
 *   save: The dialog's Save, while the form can be saved; absent, the
 *     dialog offers Leave only.
 *
 * Returns:
 *   `onNavigate(close)`, a link's click handler that closes the picker
 *   first; `leaveTo(path, options)` for a programmatic exit (a dialog's
 *   button, Browse connectors); and `dialog` to render.
 */
export function useLeaveGuard(
  dirty: boolean,
  save?: LeaveSave | null,
): {
  onNavigate: (
    close?: () => void,
  ) => (event: MouseEvent<HTMLAnchorElement>) => void;
  leaveTo: LeaveTo;
  dialog: ReactNode;
} {
  const navigate = useNavigate();
  // Where the reader is now, and whether the guard is still on screen: a
  // save that lands after the reader went Back must not take them away.
  const location = useLocation();
  const locationKey = useRef(location.key);
  locationKey.current = location.key;
  const unmounted = useRef(false);
  useEffect(() => {
    unmounted.current = false;
    return () => {
      unmounted.current = true;
    };
  }, []);
  // `from` is the location the dialog opened on.
  const [pending, setPending] = useState<{
    path: string;
    options?: LeaveOptions;
    from: string;
  } | null>(null);

  useEffect(() => {
    if (!dirty) return;
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      // Older browsers show the prompt only when returnValue is set.
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, [dirty]);

  const leaveTo: LeaveTo = (path, options) => {
    if (dirty) setPending({ path, options, from: location.key });
    else leaveNow(navigate, path, options);
  };
  const onNavigate =
    (close?: () => void) => (event: MouseEvent<HTMLAnchorElement>) => {
      close?.();
      // A Cmd, Ctrl, Shift or middle click opens a new tab or window and
      // leaves the builder where it is: nothing to lose, nothing to ask.
      const newTab =
        event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0;
      if (!dirty || newTab) return;
      event.preventDefault();
      const href = event.currentTarget.getAttribute('href');
      if (href) setPending({ path: href, from: location.key });
    };

  return {
    onNavigate,
    leaveTo,
    dialog: pending ? (
      <UnsavedChangesDialog
        name={save?.name}
        onSave={
          save
            ? async () => {
                await save.onSave();
                // Gone, or moved on meanwhile: the save stands, the exit
                // doesn't.
                if (unmounted.current) return;
                setPending(null);
                if (locationKey.current === pending.from)
                  leaveNow(navigate, pending.path, pending.options);
              }
            : undefined
        }
        error={save?.error}
        onClose={() => setPending(null)}
        onLeave={() => leaveNow(navigate, pending.path, pending.options)}
      />
    ) : null,
  };
}
