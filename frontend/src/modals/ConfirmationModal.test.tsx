import { Undo2 } from 'lucide-react';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const media = { isMobile: true, isDesktop: false };
vi.mock('../hooks', () => ({
  useMediaQuery: () => media,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import ConfirmationModal from './ConfirmationModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

describe('ConfirmationModal', () => {
  it('stays a centred dialog on phones, where Modal defaults to a sheet', async () => {
    await act(async () =>
      root.render(
        <ConfirmationModal
          message="Delete this agent?"
          modalState="ACTIVE"
          setModalState={() => undefined}
          submitLabel="Delete"
          handleSubmit={() => undefined}
        />,
      ),
    );
    const content = document.querySelector<HTMLElement>(
      '[data-slot="modal-content"]',
    )!;
    expect(content).not.toBeNull();
    expect(content.hasAttribute('data-mobile-sheet')).toBe(false);
  });
});

describe('ConfirmationModal async submit', () => {
  const submitButton = () =>
    Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === 'Delete',
    )!;

  const deferred = () => {
    let resolve!: () => void;
    let reject!: (e: unknown) => void;
    const promise = new Promise<void>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  };

  const renderModal = async (
    handleSubmit: () => void | Promise<unknown>,
    setModalState = vi.fn(),
    extra: {
      error?: string | ((reason: unknown) => string);
      children?: React.ReactNode;
      footerStart?: React.ComponentProps<
        typeof ConfirmationModal
      >['footerStart'];
      extra?: React.ComponentProps<typeof ConfirmationModal>['extra'];
    } = {},
  ) => {
    await act(async () =>
      root.render(
        <ConfirmationModal
          message="Delete this agent?"
          modalState="ACTIVE"
          setModalState={setModalState}
          submitLabel="Delete"
          handleSubmit={handleSubmit}
          error={extra.error}
          footerStart={extra.footerStart}
          extra={extra.extra}
        >
          {extra.children}
        </ConfirmationModal>,
      ),
    );
    return setModalState;
  };

  it('closes at once after a sync submit, as before', async () => {
    const handleSubmit = vi.fn();
    const setModalState = await renderModal(handleSubmit);
    await act(async () => submitButton().click());
    expect(handleSubmit).toHaveBeenCalledTimes(1);
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
  });

  it('stays open with a pending submit until the promise resolves', async () => {
    const request = deferred();
    const handleSubmit = vi.fn(() => request.promise);
    const setModalState = await renderModal(handleSubmit);
    await act(async () => submitButton().click());
    expect(setModalState).not.toHaveBeenCalled();
    expect(submitButton().getAttribute('aria-busy')).toBe('true');
    expect(submitButton().disabled).toBe(true);
    // A second click while pending does not submit again.
    await act(async () => submitButton().click());
    expect(handleSubmit).toHaveBeenCalledTimes(1);
    await act(async () => request.resolve());
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
  });

  it('keeps a failure in the dialog as a destructive alert', async () => {
    const request = deferred();
    const setModalState = await renderModal(() => request.promise, vi.fn(), {
      error: 'Could not delete the agent.',
    });
    expect(document.querySelector('[data-slot="alert"]')).toBeNull();
    await act(async () => submitButton().click());
    await act(async () => request.reject(new Error('boom')));
    expect(setModalState).not.toHaveBeenCalled();
    const alert = document.querySelector('[data-slot="alert"]')!;
    expect(alert.getAttribute('data-variant')).toBe('destructive');
    expect(alert.textContent).toContain('Could not delete the agent.');
    expect(submitButton().disabled).toBe(false);
  });

  it('falls back to a generic failure message', async () => {
    await renderModal(() => Promise.reject(new Error('boom')));
    await act(async () => submitButton().click());
    expect(
      document.querySelector('[data-slot="alert"]')?.textContent,
    ).toContain('common.actionFailed');
  });

  it('words the alert from the rejection when error is a function', async () => {
    await renderModal(() => Promise.reject(new Error('Last admin')), vi.fn(), {
      error: (reason) => `Failed: ${(reason as Error).message}`,
    });
    await act(async () => submitButton().click());
    expect(
      document.querySelector('[data-slot="alert"]')?.textContent,
    ).toContain('Failed: Last admin');
  });

  // The request runs to its end: the dialog can't be left while it is
  // pending, so what the caller does after it never follows a choice to
  // stay.
  it('holds the dialog while the submit is pending', async () => {
    const request = deferred();
    const footerStart = vi.fn((pending: boolean) => (
      <button type="button" disabled={pending}>
        Leave without saving
      </button>
    ));
    const setModalState = await renderModal(() => request.promise, vi.fn(), {
      footerStart,
    });
    const button = (label: string) =>
      Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent === label,
      )!;
    expect(button('cancel').disabled).toBe(false);
    expect(button('Leave without saving').disabled).toBe(false);
    const closeButton = () =>
      document.querySelector('button[aria-label="close"]');
    expect(closeButton()).not.toBeNull();
    await act(async () => submitButton().click());
    expect(button('cancel').disabled).toBe(true);
    expect(button('Leave without saving').disabled).toBe(true);
    // No close button, and Escape is ignored.
    expect(closeButton()).toBeNull();
    await act(async () => {
      document.body.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    expect(setModalState).not.toHaveBeenCalled();
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();
    await act(async () => request.resolve());
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
  });

  it('draws the extra and turns it off while the submit is pending', async () => {
    const request = deferred();
    const onClick = vi.fn();
    await renderModal(() => request.promise, vi.fn(), {
      extra: {
        kind: 'action',
        label: "Don't save",
        icon: Undo2,
        onClick,
        destructive: true,
      },
    });
    const dontSave = () =>
      Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent === "Don't save",
      )!;
    expect(dontSave().dataset.variant).toBe('ghost-destructive');
    expect(dontSave().disabled).toBe(false);
    await act(async () => submitButton().click());
    expect(dontSave().disabled).toBe(true);
    await act(async () => request.reject(new Error('boom')));
    expect(dontSave().disabled).toBe(false);
    await act(async () => dontSave().click());
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('gives back the choices after a failed submit', async () => {
    const request = deferred();
    await renderModal(() => request.promise, vi.fn(), {
      footerStart: (pending) => (
        <button type="button" disabled={pending}>
          Leave without saving
        </button>
      ),
    });
    await act(async () => submitButton().click());
    await act(async () => request.reject(new Error('boom')));
    const cancel = Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === 'cancel',
    )!;
    expect(cancel.disabled).toBe(false);
    expect(
      Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent === 'Leave without saving',
      )!.disabled,
    ).toBe(false);
  });

  // Closed by the caller mid-request, then opened again (for another item):
  // the first request settling late must not touch the new dialog.
  const closeAndReopen = async (
    handleSubmit: () => Promise<unknown>,
    setModalState: ReturnType<typeof vi.fn>,
  ) => {
    const rerender = (state: 'ACTIVE' | 'INACTIVE') =>
      act(async () =>
        root.render(
          <ConfirmationModal
            message="Delete this agent?"
            modalState={state}
            setModalState={setModalState as (state: string) => void}
            submitLabel="Delete"
            handleSubmit={handleSubmit}
            error="Could not delete the agent."
          />,
        ),
      );
    await rerender('INACTIVE');
    await rerender('ACTIVE');
    setModalState.mockClear();
  };

  it('ignores a failure that settles after the dialog was closed', async () => {
    const request = deferred();
    const handleSubmit = () => request.promise;
    const setModalState = await renderModal(handleSubmit, vi.fn(), {
      error: 'Could not delete the agent.',
    });
    await act(async () => submitButton().click());
    await closeAndReopen(handleSubmit, setModalState);
    await act(async () => request.reject(new Error('boom')));
    expect(document.querySelector('[data-slot="alert"]')).toBeNull();
    expect(submitButton().disabled).toBe(false);
  });

  it('ignores a success that settles after the dialog was closed', async () => {
    const request = deferred();
    const handleSubmit = () => request.promise;
    const setModalState = await renderModal(handleSubmit);
    await act(async () => submitButton().click());
    await closeAndReopen(handleSubmit, setModalState);
    await act(async () => request.resolve());
    expect(setModalState).not.toHaveBeenCalled();
  });

  it('renders children as the body', async () => {
    await renderModal(vi.fn(), vi.fn(), {
      children: <p data-testid="body">Extra</p>,
    });
    expect(document.querySelector('[data-testid="body"]')).not.toBeNull();
  });
});
