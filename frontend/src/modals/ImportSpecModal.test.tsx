import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('react-redux', () => ({ useSelector: () => 'token' }));
// A key with a warning's values renders them after it, so a test can find
// the action and parameter it names.
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: { action?: string; parameter?: string }) =>
      values?.action ? `${key}:${values.action}:${values.parameter}` : key,
  }),
}));

// A stand-in for the drop target: one click drops a valid spec.
vi.mock('../components/ui/dropzone', () => ({
  Dropzone: ({
    onDrop,
  }: {
    onDrop: (files: File[], rejections: unknown[]) => void;
  }) => (
    <button
      type="button"
      data-testid="drop"
      onClick={() => onDrop([new File(['{}'], 'spec.json')], [])}
    />
  ),
}));

const parseSpec = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: { parseSpec: (...a: unknown[]) => parseSpec(...a) },
}));

import ToolConfig from '../settings/ToolConfig';
import type { APIActionType } from '../settings/types';
import ImportSpecModal from './ImportSpecModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  parseSpec.mockResolvedValue({
    ok: true,
    json: async () => ({
      success: true,
      metadata: {
        title: 'Meridian',
        description: '',
        version: '2',
        base_url: 'https://api.example.com',
      },
      actions: [
        { name: 'get_status', method: 'get', url: 'https://api.example.com/s' },
        { name: 'book', method: 'post', url: 'https://api.example.com/b' },
      ],
    }),
  });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

describe('ImportSpecModal action rows', () => {
  it('hover on accent and mark checked rows as chosen tiles', async () => {
    await act(async () =>
      root.render(
        <ImportSpecModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          onImport={() => undefined}
        />,
      ),
    );
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="drop"]')!
        .click(),
    );
    const parse = Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === 'modals.importSpec.parse',
    )!;
    await act(async () => parse.click());
    const rows = Array.from(
      document.querySelectorAll<HTMLLabelElement>(
        'label[for^="import-spec-action-"]',
      ),
    );
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      expect(row.className).toContain('hover:bg-accent');
      expect(row.className).not.toContain('hover:bg-muted');
      expect(row.className).toContain(
        'has-[[data-state=checked]]:border-primary',
      );
      expect(row.className).toContain(
        'has-[[data-state=checked]]:bg-primary/5',
      );
    }
  });
});

it('suffixes names already in the draft and duplicates within the imported batch', async () => {
  const setTool = vi.fn();
  const action: APIActionType = {
    name: 'get_status',
    method: 'GET',
    url: 'https://example.com/original',
    description: '',
    active: true,
    headers: { type: 'object', properties: {} },
    body: { type: 'object', properties: {} },
    query_params: { type: 'object', properties: {} },
  };
  const names = ['get_status', 'get_status', 'get_status_1', 'get_status'];
  parseSpec.mockResolvedValueOnce({
    ok: true,
    json: async () => ({
      success: true,
      metadata: {
        title: 'Example',
        description: '',
        version: '1',
        base_url: 'https://example.com',
      },
      actions: names.map((name, i) => ({
        ...action,
        name,
        url: `https://example.com/${i}`,
      })),
    }),
  });
  await act(async () =>
    root.render(
      <MemoryRouter>
        <ToolConfig
          tool={{
            id: '',
            name: 'api_tool',
            displayName: 'API',
            description: '',
            status: true,
            config: { actions: { get_status: action } },
          }}
          setTool={setTool}
          handleGoBack={vi.fn()}
        />
      </MemoryRouter>,
    ),
  );
  const click = async (key: string) =>
    act(async () => {
      const button = Array.from(document.querySelectorAll('button')).find(
        (el) =>
          !el.closest('[inert]') &&
          (el.textContent === key || el.getAttribute('aria-label') === key),
      )!;
      button.click();
    });
  await click('settings.tools.importSpec');
  await act(async () =>
    document.querySelector<HTMLButtonElement>('[data-testid="drop"]')!.click(),
  );
  await click('modals.importSpec.parse');
  await click('modals.importSpec.import');
  expect(setTool).toHaveBeenCalledTimes(1);
  const actions = setTool.mock.calls[0][0].config.actions;
  expect(actions.get_status).toEqual(action);
  ['get_status_1', 'get_status_2', 'get_status_1_1', 'get_status_3'].forEach(
    (name, i) => {
      expect(actions[name]).toEqual({
        ...action,
        name,
        url: `https://example.com/${i}`,
      });
    },
  );
});

describe('ImportSpecModal metadata', () => {
  // O5: the summary is a place on the modal's surface (outline Card), the
  // version a DescriptionList, and the Base URL field sits on bg-card.
  it('groups the parsed summary in an outline Card', async () => {
    await act(async () =>
      root.render(
        <ImportSpecModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          onImport={() => undefined}
        />,
      ),
    );
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="drop"]')!
        .click(),
    );
    const parse = Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === 'modals.importSpec.parse',
    )!;
    await act(async () => parse.click());
    const title = Array.from(document.querySelectorAll('h3')).find(
      (h) => h.textContent === 'Meridian',
    )!;
    const card = title.closest<HTMLElement>('[data-slot="card"]')!;
    expect(card).not.toBeNull();
    expect(card.dataset.variant).toBe('outline');
    expect(card.className).not.toContain('bg-muted');
    const list = card.querySelector<HTMLElement>(
      '[data-slot="description-list"]',
    )!;
    expect(list).not.toBeNull();
    expect(list.querySelector('dt')?.textContent).toBe(
      'modals.importSpec.version',
    );
    const value = list.querySelector('dd')!;
    expect(value.textContent).toBe('2');
    expect(value.className).toContain('font-mono');
    const input = card.querySelector<HTMLInputElement>('input[type="text"]')!;
    expect(input.dataset.variant).toBe('default');
    const label = card.querySelector('[data-slot="form-field-label"]')!;
    expect(label.className).toContain('bg-card');
    expect(label.className).not.toContain('bg-muted');
  });
});

describe('ImportSpecModal auth warnings', () => {
  const parseWith = async (
    metadata: Record<string, unknown>,
    secondName = 'listPets',
  ) => {
    parseSpec.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        success: true,
        metadata: {
          title: 'Pets',
          description: '',
          version: '1',
          base_url: 'https://api.example.com',
          ...metadata,
        },
        actions: [
          {
            name: 'getPet',
            method: 'get',
            url: 'https://api.example.com/pets/{id}',
          },
          { name: secondName, method: 'get', url: 'https://api.example.com/p' },
        ],
      }),
    });
    await act(async () =>
      root.render(
        <ImportSpecModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          onImport={() => undefined}
        />,
      ),
    );
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="drop"]')!
        .click(),
    );
    const parse = Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent === 'modals.importSpec.parse',
    )!;
    await act(async () => parse.click());
  };

  // R1: an action whose required auth couldn't be imported (its query API key
  // shares a path parameter's name) is named in one warning Alert, above the
  // list of actions.
  it('names the action and parameter in a warning Alert', async () => {
    await parseWith({ warnings: [{ action: 'getPet', parameter: 'id' }] });
    const alerts = document.querySelectorAll<HTMLElement>(
      '[data-slot="alert"]',
    );
    expect(alerts).toHaveLength(1);
    const alert = alerts[0];
    expect(alert.dataset.variant).toBe('warning');
    expect(
      alert.querySelector('[data-slot="alert-description"]')?.textContent,
    ).toBe('modals.importSpec.authNotImported:getPet:id');
    const list = document.querySelector('label[for="import-spec-action-0"]')!;
    expect(
      alert.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  // A warning only counts for an action that will be imported: unticking the
  // warned action hides the Alert, ticking it again brings it back.
  it('lists warnings only for the actions picked', async () => {
    await parseWith({ warnings: [{ action: 'getPet', parameter: 'id' }] });
    const toggle = async (index: number) =>
      act(async () =>
        document
          .querySelector<HTMLButtonElement>(`#import-spec-action-${index}`)!
          .click(),
      );
    expect(document.querySelector('[data-slot="alert"]')).not.toBeNull();
    await toggle(1);
    expect(document.querySelector('[data-slot="alert"]')).not.toBeNull();
    await toggle(0);
    expect(document.querySelector('[data-slot="alert"]')).toBeNull();
    await toggle(0);
    expect(
      document.querySelector('[data-slot="alert-description"]')?.textContent,
    ).toBe('modals.importSpec.authNotImported:getPet:id');
  });

  it.each([0, 1])(
    'matches the warning to row %i when names coincide',
    async (index) => {
      await parseWith(
        {
          warnings: [
            { action: 'getPet', action_index: index, parameter: 'id' },
          ],
        },
        'getPet',
      );
      const warned = document.querySelector<HTMLButtonElement>(
        `#import-spec-action-${index}`,
      )!;
      expect(document.querySelector('[data-slot="alert"]')).not.toBeNull();
      await act(async () => warned.click());
      expect(document.querySelector('[data-slot="alert"]')).toBeNull();
      await act(async () => warned.click());
      expect(document.querySelector('[data-slot="alert"]')).not.toBeNull();
    },
  );

  it('shows no Alert when there are no warnings', async () => {
    await parseWith({ warnings: [] });
    expect(document.querySelector('[data-slot="alert"]')).toBeNull();
  });

  it('allows a long credential name to wrap within the warning', async () => {
    const parameter = 'a'.repeat(256);
    await parseWith({ warnings: [{ action: 'getPet', parameter }] });
    const description = document.querySelector(
      '[data-slot="alert-description"]',
    )!;
    expect(description.textContent).toContain(parameter);
    expect(description.classList.contains('min-w-0')).toBe(true);
    expect(
      description.querySelector('p')?.classList.contains('wrap-anywhere'),
    ).toBe(true);
  });

  it('explains when two credentials need the same destination', async () => {
    await parseWith({
      warnings: [
        {
          action: 'getPet',
          parameter: 'Authorization',
          reason: 'duplicate_credential',
        },
      ],
    });
    expect(
      document.querySelector('[data-slot="alert-description"]')?.textContent,
    ).toBe('modals.importSpec.authConflict:getPet:Authorization');
  });

  it('shows no Alert when an older API sends no warnings key', async () => {
    await parseWith({});
    expect(
      document.querySelector('label[for="import-spec-action-0"]'),
    ).not.toBeNull();
    expect(document.querySelector('[data-slot="alert"]')).toBeNull();
  });
});

describe('ImportSpecModal base URL', () => {
  // Imports the parsed actions with the Base URL field set to `entered` and
  // returns the URLs handed to onImport. `ownServer` lists the actions the
  // parser reports as using their own server.
  const importUrls = async (
    specBase: string,
    urls: string[],
    entered: string,
    ownServer: number[] = [],
  ) => {
    parseSpec.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        success: true,
        metadata: {
          title: 'Files',
          description: '',
          version: '1',
          base_url: specBase,
          own_server_action_indexes: ownServer,
        },
        actions: urls.map((url, i) => ({
          name: `action_${i}`,
          method: 'get',
          url,
        })),
      }),
    });
    const onImport = vi.fn();
    await act(async () =>
      root.render(
        <ImportSpecModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          onImport={onImport}
        />,
      ),
    );
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="drop"]')!
        .click(),
    );
    const button = (key: string) =>
      Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent === key,
      )!;
    await act(async () => button('modals.importSpec.parse').click());
    const input =
      document.querySelector<HTMLInputElement>('input[type="text"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, entered);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button('modals.importSpec.import').click());
    expect(onImport).toHaveBeenCalledTimes(1);
    return onImport.mock.calls[0][0].map((a: { url: string }) => a.url);
  };

  // A spec without a top-level server gives path-only URLs, which take the
  // entered base; an operation's own absolute server keeps its host.
  it('prefixes only relative action URLs when the spec has no base URL', async () => {
    expect(
      await importUrls(
        '',
        ['https://uploads.example.com/files', '/files'],
        'https://api.example.com',
        [0],
      ),
    ).toEqual([
      'https://uploads.example.com/files',
      'https://api.example.com/files',
    ]);
  });

  // An override that only contains the spec's base keeps its own URL.
  it('rebases only action URLs that start with the spec base', async () => {
    expect(
      await importUrls(
        '/api/v1',
        ['https://uploads.example.com/api/v1/files', '/api/v1/users'],
        'https://api.example.com/v2',
        [0],
      ),
    ).toEqual([
      'https://uploads.example.com/api/v1/files',
      'https://api.example.com/v2/users',
    ]);
  });

  it('does not rebase a URL that only shares a prefix with the spec base', async () => {
    expect(
      await importUrls(
        'https://api.example.com/v1',
        [
          'https://api.example.com/v10/files',
          'https://api.example.com/v1/users',
        ],
        'https://api.example.com/v2',
        [0],
      ),
    ).toEqual([
      'https://api.example.com/v10/files',
      'https://api.example.com/v2/users',
    ]);
  });

  // An override whose server starts with the spec's base is not inherited.
  it('keeps an own-server URL that starts with the spec base', async () => {
    expect(
      await importUrls(
        'https://api.example.com/v1',
        [
          'https://api.example.com/v1/uploads/files',
          'https://api.example.com/v1/users',
        ],
        'https://api.example.com/v2',
        [0],
      ),
    ).toEqual([
      'https://api.example.com/v1/uploads/files',
      'https://api.example.com/v2/users',
    ]);
  });
});
