import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const media = { isMobile: true, isDesktop: false };
vi.mock('../hooks', () => ({
  useMediaQuery: () => media,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { name?: string }) =>
      options?.name ? `${key}:${options.name}` : key,
  }),
}));

import UnsavedChangesDialog from './UnsavedChangesDialog';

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

const K = 'components.unsavedChanges';
const buttons = () =>
  Array.from(
    document.querySelectorAll<HTMLButtonElement>(
      '[data-slot="modal-content"] [data-slot="modal-footer"] button',
    ),
  );
const button = (label: string) =>
  buttons().find((b) => b.textContent === label)!;
const dialogText = () =>
  document.querySelector('[data-slot="modal-content"]')!.textContent;

describe('UnsavedChangesDialog', () => {
  it('asks to save first where saving is possible: Save is the only filled button', async () => {
    await act(async () =>
      root.render(
        <UnsavedChangesDialog
          name="Notes"
          onSave={() => Promise.resolve()}
          onClose={vi.fn()}
          onLeave={vi.fn()}
        />,
      ),
    );
    expect(dialogText()).toContain(`${K}.saveTitle`);
    expect(dialogText()).toContain(`${K}.saveDescriptionNamed:Notes`);
    expect(buttons().map((b) => b.textContent)).toEqual([
      `${K}.dontSave`,
      'cancel',
      `${K}.save`,
    ]);
    const dontSave = button(`${K}.dontSave`);
    expect(dontSave.dataset.variant).toBe('ghost-destructive');
    expect(dontSave.querySelector('svg.lucide-undo-2')).not.toBeNull();
    expect(button('cancel').dataset.variant).toBe('ghost');
    expect(button(`${K}.save`).dataset.variant).toBe('default');
    expect(
      buttons().filter((b) =>
        ['default', 'destructive'].includes(b.dataset.variant ?? ''),
      ),
    ).toHaveLength(1);
  });

  it('says the changes will be lost without naming them when there is no name', async () => {
    await act(async () =>
      root.render(
        <UnsavedChangesDialog
          onSave={() => Promise.resolve()}
          onClose={vi.fn()}
          onLeave={vi.fn()}
        />,
      ),
    );
    expect(dialogText()).toContain(`${K}.saveDescription`);
    expect(dialogText()).not.toContain(`${K}.saveDescriptionNamed`);
  });

  it('takes a submit label (Save as copy)', async () => {
    await act(async () =>
      root.render(
        <UnsavedChangesDialog
          onSave={() => Promise.resolve()}
          submitLabel="Save as copy"
          onClose={vi.fn()}
          onLeave={vi.fn()}
        />,
      ),
    );
    expect(button('Save as copy').dataset.variant).toBe('default');
  });

  it('asks to leave where saving is not possible: Cancel and a red Leave', async () => {
    const onClose = vi.fn();
    const onLeave = vi.fn();
    await act(async () =>
      root.render(<UnsavedChangesDialog onClose={onClose} onLeave={onLeave} />),
    );
    expect(dialogText()).toContain(`${K}.leaveTitle`);
    expect(dialogText()).toContain(`${K}.leaveDescription`);
    expect(buttons().map((b) => b.textContent)).toEqual([
      'cancel',
      `${K}.leave`,
    ]);
    expect(button(`${K}.leave`).dataset.variant).toBe('destructive');
    await act(async () => button(`${K}.leave`).click());
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalled();
  });

  it("leaves without saving on Don't save", async () => {
    const onSave = vi.fn(() => Promise.resolve());
    const onClose = vi.fn();
    const onLeave = vi.fn();
    await act(async () =>
      root.render(
        <UnsavedChangesDialog
          onSave={onSave}
          onClose={onClose}
          onLeave={onLeave}
        />,
      ),
    );
    await act(async () => button(`${K}.dontSave`).click());
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalled();
    expect(onSave).not.toHaveBeenCalled();
  });

  it('stays on Cancel', async () => {
    const onClose = vi.fn();
    const onLeave = vi.fn();
    await act(async () =>
      root.render(
        <UnsavedChangesDialog
          onSave={() => Promise.resolve()}
          onClose={onClose}
          onLeave={onLeave}
        />,
      ),
    );
    await act(async () => button('cancel').click());
    expect(onClose).toHaveBeenCalled();
    expect(onLeave).not.toHaveBeenCalled();
  });

  it('keeps the dialog open with the error when the save is refused', async () => {
    const onClose = vi.fn();
    const onLeave = vi.fn();
    await act(async () =>
      root.render(
        <UnsavedChangesDialog
          onSave={() => Promise.reject(new Error('name'))}
          error={(reason) => `refused: ${(reason as Error).message}`}
          onClose={onClose}
          onLeave={onLeave}
        />,
      ),
    );
    await act(async () => button(`${K}.save`).click());
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();
    expect(
      document.querySelector('[data-slot="alert"]')?.textContent,
    ).toContain('refused: name');
    expect(onClose).not.toHaveBeenCalled();
    expect(onLeave).not.toHaveBeenCalled();
    // The choices come back.
    expect(button(`${K}.dontSave`).disabled).toBe(false);
    expect(button('cancel').disabled).toBe(false);
  });

  // Enter right after the dialog appears must not lose the edits.
  it.each([
    ['saving is possible', true],
    ['saving is not possible', false],
  ])('opens with focus on Cancel where %s', async (_case, canSave) => {
    await act(async () =>
      root.render(
        <UnsavedChangesDialog
          onSave={canSave ? () => Promise.resolve() : undefined}
          onClose={vi.fn()}
          onLeave={vi.fn()}
        />,
      ),
    );
    expect(document.activeElement).toBe(button('cancel'));
  });

  it('stays a centred dialog on phones', async () => {
    await act(async () =>
      root.render(<UnsavedChangesDialog onClose={vi.fn()} onLeave={vi.fn()} />),
    );
    expect(
      document
        .querySelector('[data-slot="modal-content"]')!
        .hasAttribute('data-mobile-sheet'),
    ).toBe(false);
  });
});
