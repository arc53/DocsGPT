import i18n from 'i18next';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../locale/en.json';
import ToolConfig from '../settings/ToolConfig';
import type { APIToolType } from '../settings/types';

vi.mock('react-redux', () => ({ useSelector: () => 'token' }));
const createTool = vi.hoisted(() => vi.fn());
vi.mock('../api/services/userService', () => ({ default: { createTool } }));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const testI18n = i18n.createInstance();
const draft: APIToolType = {
  id: '',
  name: 'api_tool',
  displayName: 'Example',
  description: '',
  status: true,
  config: {
    actions: {
      get_page: {
        name: 'get_page',
        url: 'https://example.com/page',
        method: 'GET',
        description: 'Read page',
        active: true,
        headers: { type: 'object', properties: {} },
        body: { type: 'object', properties: {} },
        query_params: { type: 'object', properties: {} },
      },
    },
  },
};

let container: HTMLDivElement;
let root: Root;
const setTool = vi.fn();

const button = (text: string) =>
  Array.from(document.querySelectorAll('button')).find(
    (el) =>
      !el.closest('[inert]') &&
      (el.textContent === text || el.getAttribute('aria-label') === text),
  )!;
const dialog = () => document.querySelector<HTMLElement>('[role="dialog"]')!;
const field = () => dialog().querySelector('input')!;
const error = () => dialog().querySelector<HTMLElement>('[role="alert"]');
const click = async (label: string) => act(async () => button(label).click());
const type = async (value: string) =>
  act(async () => {
    Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!.call(field(), value);
    field().dispatchEvent(new Event('input', { bubbles: true }));
  });

beforeAll(async () => {
  await testI18n.use(initReactI18next).init({
    lng: 'en',
    resources: { en: { translation: en } },
  });
});

beforeEach(async () => {
  setTool.mockClear();
  createTool.mockClear();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root.render(
      <I18nextProvider i18n={testI18n}>
        <MemoryRouter>
          <ToolConfig tool={draft} setTool={setTool} handleGoBack={vi.fn()} />
        </MemoryRouter>
      </I18nextProvider>,
    ),
  );
  await click('Add action');
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

describe('Add action in an API tool draft', () => {
  it('labels the field, its hint and the footer in the real dialog', () => {
    expect(dialog().querySelector('h2')?.textContent).toBe('Add action');
    expect(field().labels?.[0].textContent).toContain('Action name');
    expect(field().getAttribute('aria-required')).toBe('true');
    const hint = document.getElementById(
      field().getAttribute('aria-describedby')!,
    );
    expect(hint?.textContent).toBe(
      'Use letters, numbers, underscores or hyphens.',
    );
    expect(button('Cancel')).toBeDefined();
    expect(button('Add').type).toBe('submit');
    expect(button('Add').form).toBe(field().form);
  });

  it('keeps duplicates in the field and commits the corrected GET to the draft once', async () => {
    await type('get_page');
    button('Add').focus();
    await click('Add');
    expect(setTool).not.toHaveBeenCalled();
    expect(error()?.textContent).toBe(
      'An action with this name already exists',
    );
    expect(field().getAttribute('aria-describedby')).toBe(error()?.id);
    expect(field().getAttribute('aria-invalid')).toBe('true');
    expect(field().value).toBe('get_page');
    expect(document.activeElement).toBe(field());
    await type('get_page-v2');
    expect(error()).toBeNull();
    // Enter submits the input's form, the same path as the footer.
    await act(async () => field().form!.requestSubmit());
    expect(dialog()).toBeNull();
    expect(setTool).toHaveBeenCalledTimes(1);
    expect(setTool.mock.calls[0][0].config.actions).toEqual({
      ...draft.config.actions,
      'get_page-v2': expect.objectContaining({
        name: 'get_page-v2',
        method: 'GET',
        url: '',
        active: true,
      }),
    });
    expect(createTool).not.toHaveBeenCalled();
    await click('Add action');
    expect(field().value).toBe('');
    expect(error()).toBeNull();
  });

  it('validates characters and clears the duplicate warning on cancel', async () => {
    await type('not valid!');
    await click('Add');
    expect(error()?.textContent).toBe(
      'Use letters, numbers, underscores or hyphens.',
    );
    await type('get_page');
    await click('Add');
    expect(error()?.textContent).toBe(
      'An action with this name already exists',
    );
    await click('Cancel');
    expect(setTool).not.toHaveBeenCalled();
    await click('Add action');
    expect(field().value).toBe('');
    expect(error()).toBeNull();
  });
});
