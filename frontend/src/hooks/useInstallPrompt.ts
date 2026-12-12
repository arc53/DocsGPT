import { useSyncExternalStore } from 'react';

import { isAndroid } from '../utils/browserUtils';

type InstallPrompt = Event & {
  prompt(): Promise<unknown>;
  userChoice?: Promise<unknown>;
};

let pending: InstallPrompt | null = null;
const listeners = new Set<() => void>();

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function setPrompt(event: InstallPrompt | null) {
  pending = event;
  listeners.forEach((listener) => listener());
}

/** Listen before auth finishes, since the browser can offer install before the drawer mounts. */
export function listenForInstallPrompt() {
  if (!isAndroid()) return () => {};

  const onOffer = (event: Event) => {
    const offer = event as InstallPrompt;
    if (
      typeof offer.prompt !== 'function' ||
      !window.matchMedia?.('(display-mode: browser)').matches
    )
      return;

    // Leave the browser's own install promotion available. If it uses the
    // offer, retire that exact event even when the user dismisses the dialog.
    setPrompt(offer);
    const retire = () => {
      if (pending === offer) setPrompt(null);
    };
    void offer.userChoice?.then(retire, retire);
  };
  const clear = () => setPrompt(null);
  window.addEventListener('beforeinstallprompt', onOffer);
  window.addEventListener('appinstalled', clear);
  return () => {
    window.removeEventListener('beforeinstallprompt', onOffer);
    window.removeEventListener('appinstalled', clear);
    clear();
  };
}

async function install() {
  const offer = pending;
  if (!offer) return;
  // Single-use, even on dismissal. Consume before the next tap can arrive.
  setPrompt(null);
  try {
    await offer.prompt();
  } catch {
    // The browser may have withdrawn the offer. Wait for a fresh one.
  }
}

/** The native install action, available only while Android offers a prompt. */
export function useInstallPrompt() {
  const available = useSyncExternalStore(subscribe, () => pending !== null);
  return available ? install : null;
}
