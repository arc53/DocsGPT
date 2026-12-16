import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const dispatch = vi.fn();
const currentWorkspace = vi.fn();
vi.mock('react-redux', () => ({
  useSelector: () => currentWorkspace(),
  useDispatch: () => dispatch,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { name: string }) =>
      options?.name ? `${key}(${options.name})` : key,
    i18n: { changeLanguage: () => undefined, language: 'en' },
  }),
}));
vi.mock('../components/PageToolbar', () => ({ default: () => null }));
vi.mock('./TaskModelSection', () => ({
  default: () => <h2>settings.general.sections.models</h2>,
}));

import { setModalStateDeleteConv } from '../preferences/preferenceSlice';
import General from './General';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  dispatch.mockClear();
  currentWorkspace.mockReturnValue({ kind: 'personal' });
  localStorage.setItem('selectedTheme', 'Light');
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  localStorage.clear();
  document.documentElement.classList.remove('dark');
  document.body.classList.remove('dark');
});

describe('General theme', () => {
  it('keeps one theme selected and applies changes immediately', async () => {
    localStorage.setItem('selectedTheme', 'Dark');
    await act(async () => root.render(<General />));
    const group = container.querySelector('[role="radiogroup"]')!;
    expect(group?.getAttribute('aria-label')).toBe('settings.general.theme');
    const hint = document.getElementById(
      group.getAttribute('aria-describedby')!,
    );
    expect(hint?.textContent).toBe('settings.general.themeDescription');
    const [light, dark] =
      group.querySelectorAll<HTMLButtonElement>('[role="radio"]');
    expect(dark.getAttribute('aria-checked')).toBe('true');
    await act(async () => dark.click());
    expect(dark.getAttribute('aria-checked')).toBe('true');
    expect(localStorage.getItem('selectedTheme')).toBe('Dark');
    await act(async () => light.click());
    expect(light.getAttribute('aria-checked')).toBe('true');
    expect(dark.getAttribute('aria-checked')).toBe('false');
    expect(localStorage.getItem('selectedTheme')).toBe('Light');
    expect(document.documentElement.classList.contains('dark')).toBe(false);
  });
});

describe('General danger zone', () => {
  it('keeps the warning on the outlined action in a neutral panel', async () => {
    await act(async () => root.render(<General />));
    const button = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.general.deleteAllLabel',
    )!;
    expect(button.dataset.variant).toBe('destructive-outline');
    expect(button.dataset.size).toBe('field');
    expect(button.dataset.shape).toBe('pill');
    const card = button.closest<HTMLElement>('[data-slot="card"]')!;
    expect(card.dataset.variant).toBe('subtle');
    expect(card.dataset.tone).toBeUndefined();
    expect(card.closest('section')?.querySelector('h2')?.textContent).toBe(
      'settings.general.sections.dangerZone',
    );
    expect(card.querySelector('h3')?.textContent).toBe(
      'settings.general.conversations',
    );
    const warning = document.getElementById(
      button.getAttribute('aria-describedby')!,
    );
    expect(warning?.textContent).toBe(
      'settings.general.deleteAllInWorkspace(workspace.switcher.personal)',
    );
    await act(async () => button.click());
    expect(dispatch).toHaveBeenCalledExactlyOnceWith(
      setModalStateDeleteConv('ACTIVE'),
    );
  });

  it('names the active team in the deletion warning', async () => {
    currentWorkspace.mockReturnValue({ kind: 'team', name: 'R&D' });
    await act(async () => root.render(<General />));
    expect(container.textContent).toContain(
      'settings.general.deleteAllInWorkspace(R&D)',
    );
  });
});

describe('General sections', () => {
  it('groups appearance settings below a small heading in a full-width panel', async () => {
    await act(async () => root.render(<General />));
    const heading = container.querySelector('h2')!;
    const section = heading.closest('section')!;
    const panel = section.querySelector<HTMLElement>('[data-slot="card"]')!;
    expect(section.parentElement?.classList).not.toContain('max-w-3xl');
    expect(heading.classList).toContain('uppercase');
    expect(panel.dataset.variant).toBe('subtle');
    expect(panel.contains(heading)).toBe(false);
    expect(panel.querySelectorAll('[data-slot="setting-row"]')).toHaveLength(2);
  });

  // The chat prompt is picked on the Prompts page now.
  it('has Appearance, Models and the danger zone, and no Chat section', async () => {
    await act(async () => root.render(<General />));
    const headings = Array.from(container.querySelectorAll('h2')).map(
      (h) => h.textContent,
    );
    expect(headings).toEqual([
      'settings.general.sections.appearance',
      'settings.general.sections.models',
      'settings.general.sections.dangerZone',
    ]);
    expect(container.textContent).not.toContain('settings.general.prompt');
  });
});
