import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { language: 'en' },
  }),
}));

const media = vi.hoisted(() => ({ isMobile: false, isDesktop: true }));
vi.mock('../hooks', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../hooks')>()),
  useMediaQuery: () => media,
}));

// No workspace slice: Personal, so "Yours" keeps its own heading.
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => selector({}),
}));

import type { Prompt } from '../models/misc';
import { PromptPicker, type PromptPickerProps } from './PromptPicker';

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
  document.body.innerHTML = '';
});

const PROMPTS: Prompt[] = [
  { id: 'default', name: 'default', type: 'public' },
  {
    id: 'loose',
    name: 'Loose',
    type: 'private',
    origin: 'own',
    access: 'owner',
    allowed_actions: ['edit'],
    preview: 'You answer briefly.',
    used_by: { agents: [], others: 2 },
  },
  {
    id: 'filed',
    name: 'Filed',
    type: 'private',
    origin: 'own',
    access: 'owner',
    allowed_actions: ['edit'],
    folder_id: 'f1',
    folder_path: [{ id: 'f1', name: 'Helpdesk' }],
  } as Prompt,
  {
    id: 'theirs',
    name: 'Theirs',
    type: 'private',
    origin: 'shared',
    access: 'viewer',
    allowed_actions: [],
  },
];

const renderPicker = async (props: Partial<PromptPickerProps> = {}) => {
  const onChange = vi.fn();
  await act(async () =>
    root.render(
      <MemoryRouter>
        <PromptPicker
          id="step-prompt"
          label="Prompt"
          prompts={PROMPTS}
          value="default"
          onChange={onChange}
          {...props}
        />
      </MemoryRouter>,
    ),
  );
  return { onChange };
};

const trigger = () =>
  container.querySelector<HTMLButtonElement>('[data-slot="combobox-trigger"]')!;

const openPicker = () =>
  act(async () => {
    trigger().dispatchEvent(
      new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
    );
    trigger().click();
  });

const rowValues = () =>
  Array.from(document.body.querySelectorAll('[cmdk-item]')).map((row) =>
    row.getAttribute('data-value'),
  );

const row = (value: string) =>
  Array.from(document.body.querySelectorAll<HTMLElement>('[cmdk-item]')).find(
    (item) => item.getAttribute('data-value') === value,
  )!;

const click = (el: HTMLElement) => act(async () => el.click());

const LEADING = {
  label: 'Write a prompt for this agent',
  description: 'Only this agent uses it',
};

describe('PromptPicker', () => {
  it('leads with the host row, picked while no saved prompt is', async () => {
    const { onChange } = await renderPicker({
      value: null,
      leadingOption: LEADING,
    });
    expect(trigger().textContent).toContain('Write a prompt for this agent');
    await openPicker();
    const values = rowValues();
    expect(values).toHaveLength(PROMPTS.length + 1);
    const leading = document.body.querySelector<HTMLElement>('[cmdk-item]')!;
    expect(leading.textContent).toContain('Write a prompt for this agent');
    expect(leading.textContent).toContain('Only this agent uses it');
    // No Edit unless the host opens it.
    expect(
      leading.querySelector('[data-slot="combobox-row-action"]'),
    ).toBeNull();
    expect(leading.getAttribute('data-checked')).toBe('true');
    // Not a prompt: no Edit or View on it.
    expect(leading.querySelector('[data-slot="combobox-row-action"]')).toBe(
      null,
    );
    await click(row('loose'));
    expect(onChange).toHaveBeenLastCalledWith('loose');
  });

  it('drops the title but keeps the 600px list when untitled', async () => {
    await renderPicker({ titled: false });
    await openPicker();
    const content = document.body.querySelector<HTMLElement>(
      '[data-slot="popover-content"]',
    )!;
    expect(content.querySelector('h3')).toBeNull();
    expect(content.className).toContain(
      'max-h-[min(600px,var(--radix-popover-content-available-height))]',
    );
  });

  it('sends null when the host row is picked', async () => {
    const { onChange } = await renderPicker({
      value: 'loose',
      leadingOption: LEADING,
    });
    expect(trigger().textContent).toContain('Loose');
    await openPicker();
    await click(document.body.querySelector<HTMLElement>('[cmdk-item]')!);
    expect(onChange).toHaveBeenLastCalledWith(null);
  });

  it("lists the preferred folder's prompts first, under its heading", async () => {
    await renderPicker({
      preferredFolder: { id: 'f1', heading: 'In Helpdesk' },
    });
    await openPicker();
    const groups = Array.from(document.body.querySelectorAll('[cmdk-group]'));
    expect(groups[0].querySelector('[cmdk-group-heading]')?.textContent).toBe(
      'In Helpdesk',
    );
    expect(
      Array.from(groups[0].querySelectorAll('[cmdk-item]')).map((item) =>
        item.getAttribute('data-value'),
      ),
    ).toEqual(['filed']);
  });

  it('opens the host row from its own Edit, without picking it', async () => {
    const onOpen = vi.fn();
    const { onChange } = await renderPicker({
      value: 'loose',
      leadingOption: { ...LEADING, onOpen, openLabel: 'Edit own prompt' },
    });
    await openPicker();
    const leading = document.body.querySelector<HTMLElement>('[cmdk-item]')!;
    const edit = leading.querySelector<HTMLButtonElement>(
      '[data-slot="combobox-row-action"]',
    )!;
    expect(edit.getAttribute('aria-label')).toBe('Edit own prompt');
    expect(edit.querySelector('svg.lucide-pencil')).not.toBeNull();
    expect(leading.lastElementChild).toBe(edit);
    await click(edit);
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('keeps the host row above the preferred folder', async () => {
    await renderPicker({
      value: null,
      leadingOption: LEADING,
      preferredFolder: { id: 'f1', heading: 'In Helpdesk' },
    });
    await openPicker();
    const groups = Array.from(document.body.querySelectorAll('[cmdk-group]'));
    expect(groups[0].textContent).toContain('Write a prompt for this agent');
    expect(groups[1].querySelector('[cmdk-group-heading]')?.textContent).toBe(
      'In Helpdesk',
    );
  });

  it("opens a row's prompt with Edit, or View when the role can't change it", async () => {
    const onOpenPrompt = vi.fn();
    const { onChange } = await renderPicker({ onOpenPrompt });
    await openPicker();
    const action = (value: string) =>
      row(value).querySelector<HTMLButtonElement>(
        '[data-slot="combobox-row-action"]',
      )!;
    expect(action('loose').getAttribute('aria-label')).toBe(
      'settings.prompts.editNamed',
    );
    expect(action('theirs').getAttribute('aria-label')).toBe(
      'settings.prompts.viewNamed',
    );
    expect(action('default').getAttribute('aria-label')).toBe(
      'settings.prompts.viewNamed',
    );
    await click(action('theirs'));
    expect(onOpenPrompt).toHaveBeenCalledWith(PROMPTS[3]);
    // Opening a prompt doesn't pick it.
    expect(onChange).not.toHaveBeenCalled();
  });

  it('draws no row action without onOpenPrompt, and Add only with onAddPrompt', async () => {
    await renderPicker();
    await openPicker();
    expect(
      document.body.querySelector('[data-slot="combobox-row-action"]'),
    ).toBeNull();
    const footer = document.body.querySelector(
      '[data-slot="combobox-footer"]',
    )!;
    expect(footer.querySelector('a')?.getAttribute('href')).toBe(
      '/settings/prompts',
    );
    expect(footer.querySelector('button')).toBeNull();
  });

  it("calls onAddPrompt from the footer's Add prompt", async () => {
    const onAddPrompt = vi.fn();
    await renderPicker({ onAddPrompt });
    await openPicker();
    const add = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        '[data-slot="combobox-footer"] button',
      ),
    ).find((button) => button.textContent === 'settings.prompts.addPrompt')!;
    await click(add);
    expect(onAddPrompt).toHaveBeenCalledTimes(1);
  });

  it('names the picked prompt from valueLabel when the host gives one', async () => {
    await renderPicker({ value: 'gone', valueLabel: 'Saved elsewhere' });
    expect(trigger().textContent).toContain('Saved elsewhere');
  });

  // A pick hands focus back to the trigger, not the page.
  it('keeps focus on the trigger once a listed prompt is picked', async () => {
    function Host() {
      const [value, setValue] = useState<string | null>(null);
      return (
        <MemoryRouter>
          <PromptPicker
            id="step-prompt"
            label="Prompt"
            prompts={PROMPTS}
            value={value}
            onChange={setValue}
            leadingOption={LEADING}
            onOpenPrompt={vi.fn()}
          />
        </MemoryRouter>
      );
    }
    await act(async () => root.render(<Host />));
    const before = trigger();
    await openPicker();
    await click(row('loose'));
    expect(trigger()).toBe(before);
    // The popover hands focus back on a timer once it unmounts.
    await vi.waitFor(() => expect(document.activeElement).toBe(before));
  });

  it('names the host row as picked with its selectedLabel', async () => {
    await renderPicker({
      value: null,
      leadingOption: { ...LEADING, selectedLabel: 'Written for this agent' },
    });
    expect(trigger().textContent).toContain('Written for this agent');
    expect(trigger().textContent).not.toContain('Write a prompt');
    await openPicker();
    expect(document.body.querySelector('[cmdk-item]')!.textContent).toContain(
      'Write a prompt for this agent',
    );
  });

  // A teammate's prompt on the step: the caller's list doesn't hold it, so
  // it gets a row of its own, picked, with no Edit or View, until another
  // row replaces it.
  it('keeps a row for a picked prompt the list does not hold', async () => {
    const { onChange } = await renderPicker({
      value: 'p9',
      valueLabel: "Lena's rules",
      unlistedLine: 'Added by lena@example.com',
      leadingOption: LEADING,
      onOpenPrompt: vi.fn(),
    });
    expect(trigger().textContent).toContain("Lena's rules");
    await openPicker();
    const kept = row('p9');
    expect(kept.textContent).toContain("Lena's rules");
    expect(kept.textContent).toContain('Added by lena@example.com');
    expect(kept.getAttribute('data-checked')).toBe('true');
    expect(kept.querySelector('[data-slot="combobox-row-action"]')).toBeNull();
    await click(document.body.querySelector<HTMLElement>('[cmdk-item]')!);
    expect(onChange).toHaveBeenLastCalledWith(null);
  });
});
