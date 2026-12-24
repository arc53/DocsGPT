import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-redux', () => ({
  useSelector: () => 'token',
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, fallback?: unknown) =>
      typeof fallback === 'string' ? fallback : key,
  }),
}));

vi.mock('../hooks', () => ({ useDarkTheme: () => [false, () => {}] }));
type ConfirmProps = {
  message: string;
  description?: string;
  modalState: string;
  setModalState: (state: string) => void;
  submitLabel: string;
  handleSubmit: () => void | Promise<unknown>;
  cancelLabel?: string;
  handleCancel?: () => void;
  error?: string;
  extra?: {
    kind: string;
    label?: string;
    destructive?: boolean;
    onClick?: () => void;
  };
};
const confirm = vi.hoisted(() => ({
  props: null as null | ConfirmProps,
}));
vi.mock('../modals/ConfirmationModal', () => ({
  // Only an open confirm counts.
  default: (props: ConfirmProps) => {
    if (props.modalState === 'ACTIVE') confirm.props = props;
    return null;
  },
}));
vi.mock('../modals/AddActionModal', () => ({ default: () => null }));
vi.mock('../modals/ImportSpecModal', () => ({ default: () => null }));

const updateTool = vi.fn();
const createTool = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    updateTool: (...args: unknown[]) => updateTool(...args),
    createTool: (...args: unknown[]) => createTool(...args),
    deleteTool: () => Promise.resolve(),
  },
}));

import type { APIToolType, ParameterGroupType, UserToolType } from './types';
import ToolConfig from './ToolConfig';

/** A heading as "title [count]": SectionHeader draws the count in its own span. */
const titleWithCount = (h: Element | null | undefined) =>
  h
    ? `${h.firstChild?.textContent} [${h.querySelector('[data-slot="count"]')?.textContent}]`
    : undefined;

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const userTool = {
  id: 'tool-1',
  name: 'brave_search',
  displayName: 'Brave',
  description: '',
  status: true,
  config: {},
  actions: [
    {
      name: 'search',
      description: 'Search the web',
      active: true,
      parameters: {
        type: 'object',
        properties: {
          q: {
            type: 'string',
            description: '',
            value: '',
            filled_by_llm: true,
          },
        },
      },
    },
  ],
} as unknown as UserToolType;

const multiTool = {
  ...userTool,
  actions: [
    ...userTool.actions,
    { ...userTool.actions[0], name: 'read_article' },
  ],
};

const apiTool = {
  id: 'tool-2',
  name: 'api_tool',
  displayName: 'API',
  description: '',
  status: true,
  config: {
    actions: {
      list: {
        name: 'list',
        method: 'POST',
        url: 'https://example.com',
        description: 'List things',
        active: true,
        body: { type: 'object', properties: {} },
        headers: {
          type: 'object',
          properties: {
            Accept: {
              type: 'string',
              description: '',
              value: '',
              filled_by_llm: false,
            },
          },
        },
        query_params: { type: 'object', properties: {} },
        body_content_type: 'application/json',
        body_encoding_rules: {},
      },
    },
  },
} as unknown as APIToolType;

describe('ToolConfig', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    updateTool.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async (
    tool: UserToolType | APIToolType,
    menuOptions?: React.ComponentProps<typeof ToolConfig>['menuOptions'],
  ) => {
    await act(async () => {
      root.render(
        <ToolConfig
          tool={tool}
          setTool={() => {}}
          handleGoBack={() => {}}
          menuOptions={menuOptions}
        />,
      );
    });
  };

  const selectOption = async (trigger: Element, label: string) => {
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
    });
    const option = Array.from(
      document.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((el) => el.textContent === label)!;
    await act(async () => option.click());
  };

  const buttonByText = (text: string) =>
    Array.from(container.querySelectorAll<HTMLElement>('button')).find(
      (el) => !el.closest('[inert]') && el.textContent === text,
    );

  // The field height every page header's buttons share.
  it('renders the header Save as a field pill with no class overrides', async () => {
    await render(userTool);
    const save = buttonByText('settings.tools.save');
    expect(
      save?.closest('[data-slot="action-bar"]')?.getAttribute('data-place'),
    ).toBe('chrome');
    expect(save?.dataset.size).toBe('field');
    expect(save?.dataset.shape).toBe('pill');
    expect(save?.className).not.toMatch(/text-white|text-xs/);
  });

  // The tool's ⋯ ends the crumb row, after Save.
  it('puts the menu after Save', async () => {
    await render(userTool, [{ label: 'Rename', onClick: vi.fn() }]);
    const save = buttonByText('settings.tools.save')!;
    const items = save.closest('[data-slot="action-bar-items"]');
    expect(items?.lastElementChild?.getAttribute('aria-label')).toBe(
      'settings.tools.toolActions',
    );
  });

  it('names the field even without an icon and keeps the saved name in the bar until Save', async () => {
    await render({ ...userTool, name: 'unknown_tool', customName: 'Saved' });
    const row = container.querySelector('[data-slot="setting-row"]')!;
    const input = row.querySelector('input')!;
    expect(row.querySelector('label')?.htmlFor).toBe(input.id);
    expect(
      document.getElementById(input.getAttribute('aria-describedby')!)
        ?.textContent,
    ).toBe('settings.tools.customNameHint');
    expect(input.placeholder).toBe('Brave');
    expect(row.closest('[data-slot="card"]')).not.toBeNull();
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set?.call(input, 'Edited');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const bar = container.querySelector('[data-slot="action-bar"]')!;
    expect(
      bar.querySelector(
        '[data-slot="action-bar-lead"] [data-slot="action-bar-title"]',
      )?.textContent,
    ).toBe('Saved');
    expect(
      bar.querySelector(
        '[data-slot="action-bar-items"] [data-slot="action-bar-status"]',
      )?.textContent,
    ).toBe('settings.tools.unsavedChanges');
    expect(bar.querySelector('[aria-haspopup="menu"]')).toBeNull();
    expect(container.textContent).not.toContain(
      'settings.tools.authentication',
    );
  });

  it('omits authentication when no field applies', async () => {
    await render({
      ...userTool,
      configRequirements: {
        key: {
          type: 'string',
          label: 'Key',
          description: '',
          depends_on: { mode: 'token' },
        },
      },
    } as UserToolType);
    expect(container.textContent).not.toContain(
      'settings.tools.authentication',
    );
  });

  it('renders the actions search as a labelled pill SearchInput with an inset icon', async () => {
    await render(multiTool);
    const label = Array.from(container.querySelectorAll('label')).find(
      (el) => el.textContent === 'settings.tools.searchActions',
    );
    const search = label?.htmlFor
      ? container.querySelector<HTMLInputElement>(
          `input[id="${label.htmlFor}"]`,
        )
      : null;
    expect(search?.dataset.shape).toBe('pill');
    expect(search?.className).toContain('pl-10');
    expect(search?.parentElement?.querySelector('svg')).not.toBeNull();
  });

  it('renders the parameter table fields at the small Input size', async () => {
    await render(userTool);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    const tableInputs = Array.from(
      container.querySelectorAll<HTMLInputElement>('table input[data-slot]'),
    );
    expect(tableInputs.length).toBeGreaterThan(0);
    tableInputs.forEach((input) => {
      expect(input.dataset.size).toBe('sm');
      expect(input.className).not.toMatch(/rounded-lg|h-auto/);
    });
  });

  it('shows a failed save as a destructive Alert', async () => {
    updateTool.mockRejectedValue(new Error('nope'));
    await render({ ...userTool, customName: '' });
    const name = container.querySelector<HTMLInputElement>(
      '[data-slot="setting-row"] input',
    );
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set;
      setter?.call(name, 'Renamed');
      name?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      buttonByText('settings.tools.save')?.click();
    });
    const alert = container.querySelector<HTMLElement>('[role="alert"]');
    expect(alert?.textContent).toBe('settings.tools.saveFailed');
    expect(alert?.className).toContain('text-destructive');
  });

  // ConfirmationModal stays pending on the returned promise; a failed save
  // and leave rejects so the error stays in the dialog.
  it('keeps a failed save-and-leave in the unsaved-changes dialog', async () => {
    updateTool.mockRejectedValue(new Error('nope'));
    const handleGoBack = vi.fn();
    await act(async () => {
      root.render(
        <ToolConfig
          tool={{ ...userTool, customName: '' }}
          setTool={() => {}}
          handleGoBack={handleGoBack}
        />,
      );
    });
    const name = container.querySelector<HTMLInputElement>(
      '[data-slot="setting-row"] input',
    );
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set;
      setter?.call(name, 'Renamed');
      name?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    confirm.props = null;
    await act(async () => buttonByText('settings.tools.label')?.click());
    expect(confirm.props).not.toBeNull();
    expect(confirm.props!.error).toBe('settings.tools.saveFailed');
    let result: void | Promise<unknown>;
    await act(async () => {
      result = confirm.props!.handleSubmit();
      if (result) result.catch(() => undefined);
    });
    await expect(result!).rejects.toThrow();
    expect(handleGoBack).not.toHaveBeenCalled();
  });

  it('asks "Save changes before leaving?" and stays, with the edits, on Cancel', async () => {
    const handleGoBack = vi.fn();
    await act(async () => {
      root.render(
        <ToolConfig
          tool={{ ...userTool, customName: '' }}
          setTool={() => {}}
          handleGoBack={handleGoBack}
        />,
      );
    });
    const name = () =>
      container.querySelector<HTMLInputElement>(
        '[data-slot="setting-row"] input',
      );
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set;
      setter?.call(name(), 'Renamed');
      name()?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    confirm.props = null;
    await act(async () => buttonByText('settings.tools.label')?.click());
    const dialog = confirm.props!;
    expect(dialog.message).toBe('components.unsavedChanges.saveTitle');
    expect(dialog.description).toBe(
      'components.unsavedChanges.saveDescriptionNamed',
    );
    expect(dialog.submitLabel).toBe('components.unsavedChanges.save');
    // Cancel is the generic one, and it doesn't leave.
    expect(dialog.cancelLabel).toBeUndefined();
    expect(dialog.handleCancel).toBeUndefined();
    // Don't save is the red Quiet extra (ConfirmationModal turns it off
    // while Save runs).
    expect(dialog.extra).toMatchObject({
      kind: 'action',
      label: 'components.unsavedChanges.dontSave',
      destructive: true,
    });

    // Cancel closes the dialog and stays on the tool, the edit kept.
    confirm.props = null;
    await act(async () => dialog.setModalState('INACTIVE'));
    expect(confirm.props).toBeNull();
    expect(handleGoBack).not.toHaveBeenCalled();
    expect(name()?.value).toBe('Renamed');

    // Don't save goes back.
    await act(async () => buttonByText('settings.tools.label')?.click());
    await act(async () => confirm.props!.extra!.onClick!());
    expect(handleGoBack).toHaveBeenCalledTimes(1);
  });

  it('shows a save the server refused as failed', async () => {
    updateTool.mockResolvedValue({ ok: false, status: 400 });
    await render({ ...userTool, customName: '' });
    const name = container.querySelector<HTMLInputElement>(
      '[data-slot="setting-row"] input',
    );
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set;
      setter?.call(name, 'Renamed');
      name?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      buttonByText('settings.tools.save')?.click();
    });
    expect(
      container.querySelector<HTMLElement>('[role="alert"]')?.textContent,
    ).toBe('settings.tools.saveFailed');
  });

  it('marks an MCP action whose description reads like a prompt injection', async () => {
    const scored = (name: string, p: number) => ({
      ...userTool.actions[0],
      name,
      injection: { p, scorer: 'arc-decide:v0.2' },
    });
    await render({
      ...userTool,
      name: 'mcp_tool',
      actions: [scored('search', 0.71), scored('fetch', 0.1)],
    } as UserToolType);
    const badges = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="badge"]'),
    ).filter(
      (badge) => badge.textContent === 'settings.connectors.injection.flagged',
    );
    expect(badges).toHaveLength(1);
    expect(badges[0].dataset.variant).toBe('warning');
    expect(badges[0].closest('button')?.textContent).toContain('Search');
  });

  describe('a shared MCP server', () => {
    const mcpTool = (authType: string) =>
      ({
        id: 'mcp-1',
        name: 'mcp_tool',
        displayName: 'MCP',
        description: '',
        status: true,
        access: 'editor',
        allowed_actions: ['edit', 'edit_credentials', 'use', 'use_in_own'],
        config: {
          server_url: 'https://mcp.example.com/mcp',
          transport_type: 'sse',
          auth_type: authType,
        },
        configRequirements: {
          server_url: { type: 'string', label: 'Server URL', secret: false },
          auth_type: { type: 'string', label: 'Auth', secret: false },
        },
        actions: [],
      }) as unknown as UserToolType;

    const rename = async () => {
      const name = container.querySelector<HTMLInputElement>(
        '[data-slot="setting-row"] input',
      );
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(
          HTMLInputElement.prototype,
          'value',
        )?.set;
        setter?.call(name, 'Renamed');
        name?.dispatchEvent(new Event('input', { bubbles: true }));
      });
      await act(async () => {
        buttonByText('settings.tools.save')?.click();
      });
    };

    it('locks the connection of an OAuth server and saves without it', async () => {
      updateTool.mockResolvedValue({ ok: true });
      await render(mcpTool('oauth'));
      expect(container.querySelector('fieldset')?.disabled).toBe(true);
      expect(
        container.querySelector<HTMLButtonElement>('[role="combobox"]')
          ?.disabled,
      ).toBe(true);
      await rename();
      expect(updateTool).toHaveBeenCalledTimes(1);
      expect(updateTool.mock.calls[0][0]).not.toHaveProperty('config');
      expect(updateTool.mock.calls[0][0].customName).toBe('Renamed');
    });

    it('still lets an editor change a non-OAuth server', async () => {
      updateTool.mockResolvedValue({ ok: true });
      await render(mcpTool('bearer'));
      expect(container.querySelector('fieldset')?.disabled).toBe(false);
      expect(container.querySelector('[role="combobox"]')?.textContent).toBe(
        'settings.tools.mcp.transports.sse',
      );
      await rename();
      expect(updateTool.mock.calls[0][0].config.transport_type).toBe('sse');
    });
  });

  it('renders the API tool header actions as outline pills', async () => {
    await render(apiTool);
    for (const label of [
      'settings.tools.importSpec',
      'settings.tools.addAction',
    ]) {
      const button = buttonByText(label);
      expect(button?.dataset.variant).toBe('outline');
      expect(button?.dataset.size).toBe('field');
      expect(button?.querySelector('svg')).not.toBeNull();
      expect(button?.dataset.shape).toBe('pill');
    }
  });

  it('renders Actions as a section title with the API buttons as its actions', async () => {
    await render(apiTool);
    const heading = Array.from(container.querySelectorAll('h2')).find(
      (el) => el.textContent === 'settings.tools.actions',
    );
    expect(heading?.className).toContain('text-lg font-semibold');
    const header = heading?.closest('[data-slot="action-bar"]');
    expect(header?.contains(buttonByText('settings.tools.importSpec')!)).toBe(
      true,
    );
    expect(header?.contains(buttonByText('settings.tools.addAction')!)).toBe(
      true,
    );
  });

  it('renders Actions as a section title without buttons on a non-API tool', async () => {
    await render(userTool);
    const heading = Array.from(container.querySelectorAll('h2')).find(
      (el) => el.textContent === 'settings.tools.actions',
    );
    expect(heading?.className).toContain('text-lg font-semibold');
    expect(buttonByText('settings.tools.importSpec')).toBeUndefined();
  });

  it('renders the API action form as square fields with remove icons', async () => {
    await render(apiTool);
    const deleteAction = container.querySelector<HTMLElement>(
      'button[aria-label="settings.tools.deleteAction"]',
    );
    expect(deleteAction?.hasAttribute('title')).toBe(false);
    expect(deleteAction?.dataset.variant).toBe('ghost-destructive-on-accent');
    expect(deleteAction?.dataset.size).toBe('icon-sm');

    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    const urlField = container.querySelector<HTMLInputElement>(
      'input[value="https://example.com"]',
    );
    expect(urlField?.dataset.shape).not.toBe('pill');
    expect(urlField?.dataset.size).toBe('default');
    const triggers = Array.from(
      container.querySelectorAll<HTMLElement>(
        'fieldset [data-slot="select-trigger"]',
      ),
    );
    expect(triggers).toHaveLength(2);
    triggers.forEach((trigger) => {
      expect(trigger.dataset.size).toBe('field');
      expect(trigger.dataset.shape).not.toBe('pill');
      expect(trigger.className).not.toContain('rounded-3xl');
    });
    const addNew = buttonByText('settings.tools.add');
    expect(addNew?.dataset.variant).toBe('outline');
    expect(addNew?.dataset.shape).toBe('pill');
    const removeRow = container.querySelector<HTMLElement>(
      'table button[data-variant="ghost-destructive"]',
    );
    expect(removeRow?.dataset.size).toBe('icon-sm');
  });

  it('renders the body type hint as a FormField hint and the action sections as xs sub-headings', async () => {
    await render(apiTool);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    const hint = Array.from(container.querySelectorAll('p')).find(
      (el) => el.textContent === 'settings.tools.bodyTypeHint.json',
    );
    expect(hint?.className).toBe('text-muted-foreground text-xs');
    expect(hint?.id).toBeTruthy();
    expect(
      container.querySelector(`[aria-describedby~="${hint?.id}"]`),
    ).not.toBeNull();
    const headers = Array.from(container.querySelectorAll('h4')).find(
      (el) => el.textContent === 'settings.tools.headers',
    );
    expect(headers?.className).toContain('text-sm font-semibold');
  });

  it('renders the property type as a small Select, not a native select', async () => {
    const list = (apiTool.config as { actions: Record<string, object> }).actions
      .list;
    await render({
      ...apiTool,
      config: {
        actions: {
          list: {
            ...list,
            query_params: {
              type: 'object',
              properties: {
                limit: {
                  type: 'integer',
                  description: '',
                  value: '',
                  filled_by_llm: true,
                },
              },
            },
          },
        },
      },
    } as unknown as APIToolType);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    expect(container.querySelector('select:not([aria-hidden])')).toBeNull();
    const typeTrigger = container.querySelector<HTMLElement>(
      'table [data-slot="select-trigger"]',
    );
    expect(typeTrigger?.dataset.size).toBe('sm');
    expect(typeTrigger?.getAttribute('aria-label')).toBe(
      'settings.tools.parameterField',
    );
    expect(typeTrigger?.textContent).toBe(
      'settings.tools.parameterTypes.integer',
    );
  });

  it('opens an action with a real button whose body is a Collapsible', async () => {
    await render(apiTool);
    const toggle = container.querySelector<HTMLButtonElement>(
      'button[aria-expanded][aria-controls]',
    )!;
    expect(toggle).not.toBeNull();
    expect(container.querySelector('[role="button"]')).toBeNull();
    expect(toggle.textContent).toContain('POST');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    // The row's other controls sit beside the toggle, not inside it.
    expect(toggle.querySelector('button')).toBeNull();
    const body = container.querySelector<HTMLElement>(
      `#${CSS.escape(toggle.getAttribute('aria-controls')!)}`,
    )!;
    expect(body.dataset.slot).toBe('collapsible');
    expect(body.dataset.state).toBe('closed');
    await act(async () => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(body.dataset.state).toBe('open');
    expect(
      body.querySelector('input[value="https://example.com"]'),
    ).not.toBeNull();
  });

  // O5: a framed action row follows Row states, like Logs' rows: no fill at
  // rest, accent on hover, secondary while open.
  it.each([
    ['API', apiTool],
    ['built-in', userTool],
  ] as const)(
    'draws the %s action header with the row-state recipe',
    async (_, tool) => {
      await render(tool);
      const toggle = container.querySelector<HTMLButtonElement>(
        'button[aria-expanded][aria-controls]',
      )!;
      const header = toggle.parentElement!;
      expect(header.className).not.toContain('bg-muted');
      expect(header.className).toContain('hover:bg-accent');
      expect(header.className).not.toContain('bg-secondary');
      await act(async () => toggle.click());
      expect(header.className).toContain('bg-secondary');
      expect(header.className).not.toContain('bg-muted');
    },
  );

  it('uses the on-accent destructive trash on an API action header', async () => {
    await render(apiTool);
    const toggle = container.querySelector<HTMLButtonElement>(
      'button[aria-expanded][aria-controls]',
    )!;
    const trash = toggle.parentElement!.querySelector<HTMLElement>(
      'button[aria-label="settings.tools.deleteAction"]',
    )!;
    expect(trash).not.toBeNull();
    expect(trash.dataset.variant).toBe('ghost-destructive-on-accent');
  });

  it('draws the API action form fields square', async () => {
    await render(apiTool);
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>(
          'button[aria-expanded][aria-controls]',
        )!
        .click(),
    );
    const body = container.querySelector('[data-slot="collapsible"]')!;
    // Form fields are square; the row buttons keep their pill.
    expect(
      body.querySelector(
        'input[data-shape="pill"], [data-slot="select-trigger"][data-shape="pill"]',
      ),
    ).toBeNull();
    expect(body.querySelectorAll('input').length).toBeGreaterThan(1);
  });

  it('renders the parameter table from the ui/table parts', async () => {
    await render(userTool);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    expect(container.querySelector('.table-default')).toBeNull();
    const table = container.querySelector('table');
    expect(table?.dataset.slot).toBe('table');
    expect(table?.textContent).toContain(
      'settings.tools.parameterTypes.string',
    );
    expect(table?.closest('[data-slot="table-container"]')).not.toBeNull();
    const heads = Array.from(table?.querySelectorAll('th') ?? []);
    expect(heads.length).toBe(5);
    heads.forEach((th) => expect(th.dataset.slot).toBe('table-header'));
    table?.querySelectorAll('td').forEach((td) => {
      expect(td.dataset.slot).toBe('table-cell');
    });
  });

  it('renders the API property tables from the ui/table parts with 40px delete columns', async () => {
    await render(apiTool);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    expect(container.querySelector('.table-default')).toBeNull();
    const tables = Array.from(container.querySelectorAll('table'));
    expect(tables).toHaveLength(1);
    tables.forEach((table) => {
      expect(table.dataset.slot).toBe('table');
      expect(table.closest('[data-slot="table-container"]')).not.toBeNull();
      table.querySelectorAll('th').forEach((th) => {
        expect(th.scope).toBe('col');
        expect(th.dataset.slot).toBe('table-header');
        expect(th.className).not.toContain('!');
      });
    });
    const deleteCell = container
      .querySelector('table button[data-variant="ghost-destructive"]')
      ?.closest('td');
    expect(deleteCell?.dataset.slot).toBe('table-cell');
    expect(deleteCell?.style.getPropertyValue('--cell-width')).toBe('40px');
    expect(deleteCell?.className).toContain('text-center');
    expect(deleteCell?.className).not.toMatch(/p-0|!/);
  });

  it('fixes the Name column at 14rem so editing a key moves nothing', async () => {
    await render(apiTool);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    const tables = Array.from(container.querySelectorAll('table'));
    expect(tables).toHaveLength(1);
    for (const table of tables) {
      const name = table.querySelector<HTMLElement>('th')!;
      expect(name.textContent).toBe('settings.tools.name');
      expect(name.style.getPropertyValue('--cell-width')).toBe('14rem');
    }
    expect(container.innerHTML).not.toMatch(/min-w-\[(130|175)\.5px\]/);
    const key = container.querySelector<HTMLButtonElement>(
      'button[aria-label="settings.tools.renameParameter"]',
    )!;
    await act(async () => key.click());
    const save = container.querySelector<HTMLElement>(
      'table button[aria-label="settings.tools.save"]',
    )!;
    expect(save.dataset.size).toBe('icon-sm');
    const icons = save.parentElement!;
    expect(icons.className).toContain('flex');
    expect(icons.className).toContain('shrink-0');
    expect(icons.className).toContain('gap-1');
    const row = icons.parentElement!;
    expect(row.className).toContain('flex');
    expect(row.className).toContain('items-center');
    expect(row.className).toContain('gap-2');
    const input = row.querySelector('input')!;
    expect(input.className).toContain('min-w-0');
    expect(input.className).toContain('flex-1');
  });

  it('renders the add-property Cancel as a ghost pill', async () => {
    await render(apiTool);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    await act(async () => {
      buttonByText('settings.tools.add')?.click();
    });
    const cancel = buttonByText('settings.tools.cancel');
    expect(cancel?.dataset.variant).toBe('ghost');
    expect(cancel?.dataset.size).toBe('sm');
    expect(cancel?.dataset.shape).toBe('pill');
  });

  it('creates a draft OpenAPI tool on its first save, not before', async () => {
    createTool.mockResolvedValue({ ok: true });
    updateTool.mockClear();
    await render({ ...apiTool, id: '' } as APIToolType);
    expect(createTool).not.toHaveBeenCalled();
    await act(async () => buttonByText('settings.tools.save')!.click());
    expect(updateTool).not.toHaveBeenCalled();
    expect(createTool.mock.calls[0][0]).toMatchObject({ name: 'api_tool' });
  });

  describe('access', () => {
    const viewer = { access: 'viewer', allowed_actions: ['use'] };
    const editorNoCreds = {
      access: 'editor',
      allowed_actions: ['edit', 'use', 'use_in_own'],
    };
    const configTool = {
      ...userTool,
      configRequirements: {
        token: { type: 'string', label: 'Token', secret: true, required: true },
      },
      config: { has_encrypted_credentials: true },
    } as unknown as UserToolType;
    // A disabled fieldset disables its controls in the browser; jsdom doesn't
    // apply that to `:disabled`, so check for the fieldset as well.
    const disabled = (el: Element) =>
      el.matches(':disabled') || el.closest('fieldset[disabled]') !== null;
    const nameInput = () =>
      container.querySelector<HTMLInputElement>(
        '[data-slot="setting-row"] input',
      )!;
    const expandFirstAction = async () => {
      await act(async () => {
        (
          container.querySelector(
            'button[aria-expanded][aria-controls]',
          ) as HTMLElement
        ).click();
      });
    };

    it('opens read-only without edit or edit_credentials: no Save, every field disabled', async () => {
      await render({ ...configTool, ...viewer } as UserToolType);
      expect(buttonByText('settings.tools.save')).toBeUndefined();
      const note = container.querySelector('[data-slot="alert"]');
      expect(note?.getAttribute('role')).toBe('note');
      expect(note?.textContent).toBe('common.viewOnlyNotice');
      expect(nameInput().disabled).toBe(true);
      const secret = container.querySelector<HTMLInputElement>(
        'input[type="password"]',
      );
      expect(secret && disabled(secret)).toBe(true);
      expect(secret?.value).toBe('');
      expect(secret?.placeholder).not.toContain('•');
      expect(container.textContent).toContain('common.savedSecretHint');
      container
        .querySelectorAll<HTMLButtonElement>('[role="switch"]')
        .forEach((sw) => expect(disabled(sw)).toBe(true));
      await expandFirstAction();
      container
        .querySelectorAll<HTMLInputElement>('table input')
        .forEach((input) => expect(disabled(input)).toBe(true));
    });

    it('keeps the actions search usable when read-only', async () => {
      await render({ ...multiTool, ...viewer } as UserToolType);
      const label = Array.from(container.querySelectorAll('label')).find(
        (el) => el.textContent === 'settings.tools.searchActions',
      )!;
      expect(
        container.querySelector<HTMLInputElement>(
          `input[id="${label.htmlFor}"]`,
        )?.disabled,
      ).toBe(false);
    });

    it('hides the API tool Import and Add action buttons when read-only', async () => {
      await render({ ...apiTool, ...viewer } as APIToolType);
      expect(buttonByText('settings.tools.importSpec')).toBeUndefined();
      expect(buttonByText('settings.tools.addAction')).toBeUndefined();
    });

    it('lets an editor without edit_credentials rename but not touch credentials', async () => {
      await render({ ...configTool, ...editorNoCreds } as UserToolType);
      expect(nameInput().disabled).toBe(false);
      // Not a view-only form: the editor can still save a rename.
      expect(container.textContent).not.toContain('common.viewOnlyNotice');
      const authInputs = Array.from(
        container.querySelectorAll<HTMLInputElement>('input'),
      ).filter((i) => i !== nameInput() && !i.closest('table'));
      const credential = authInputs.find((i) => i.type === 'password');
      expect(credential && disabled(credential)).toBe(true);
    });

    it('locks fixed values for anyone but the owner', async () => {
      // Even an editor who may change credentials: the server refuses a fixed
      // value from anyone but the owner.
      await render({
        ...userTool,
        access: 'editor',
        allowed_actions: ['edit', 'edit_credentials', 'use', 'use_in_own'],
      } as UserToolType);
      await act(async () => {
        (
          container.querySelector(
            'button[aria-expanded][aria-controls]',
          ) as HTMLElement
        ).click();
      });
      const filled = container.querySelector('table [role="combobox"]');
      expect(filled?.hasAttribute('disabled')).toBe(true);
      const tableInputs = Array.from(
        container.querySelectorAll<HTMLInputElement>('table input[data-slot]'),
      );
      // The description stays editable; the value is the fixed one.
      expect(tableInputs.at(-1)?.disabled).toBe(true);
    });

    it('says why the credentials are locked for an editor without edit_credentials', async () => {
      await render({ ...configTool, ...editorNoCreds } as UserToolType);
      const note = container.querySelector('[data-slot="alert"]');
      expect(note?.getAttribute('role')).toBe('note');
      expect(note?.textContent).toBe('common.credentialsLockedNotice');
    });

    it('shows no credentials note to a role that may change them', async () => {
      await render({
        ...configTool,
        access: 'editor',
        allowed_actions: ['edit', 'edit_credentials', 'use'],
      } as UserToolType);
      expect(container.textContent).not.toContain(
        'common.credentialsLockedNotice',
      );
    });

    // The connection's secret is the owner's alone: the server refuses any
    // credential change from anyone else, so the form must not offer one.
    it("locks a connected tool's credentials for an editor allowed to change credentials", async () => {
      updateTool.mockResolvedValue({ ok: true });
      await render({
        ...configTool,
        connection_id: 'owner-conn',
        access: 'editor',
        allowed_actions: ['edit', 'edit_credentials', 'use'],
      } as UserToolType);
      const note = container.querySelector('[data-slot="alert"]');
      expect(note?.textContent).toBe('common.credentialsLockedNotice');
      const credential = container.querySelector<HTMLInputElement>(
        'input[type="password"]',
      );
      expect(credential && disabled(credential)).toBe(true);
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(
          HTMLInputElement.prototype,
          'value',
        )?.set;
        setter?.call(nameInput(), 'Renamed');
        nameInput().dispatchEvent(new Event('input', { bubbles: true }));
      });
      await act(async () => {
        buttonByText('settings.tools.save')?.click();
      });
      expect(updateTool).toHaveBeenCalledTimes(1);
      expect(updateTool.mock.calls[0][0]).not.toHaveProperty('config');
    });

    it("keeps a connected tool's credentials open to its owner", async () => {
      await render({
        ...configTool,
        connection_id: 'my-conn',
        access: 'owner',
      } as UserToolType);
      expect(container.textContent).not.toContain(
        'common.credentialsLockedNotice',
      );
    });

    it("disables an API tool's URL and header values without edit_credentials", async () => {
      await render({ ...apiTool, ...editorNoCreds } as APIToolType);
      await expandFirstAction();
      const url = Array.from(
        container.querySelectorAll<HTMLInputElement>('input'),
      ).find((i) => i.value === 'https://example.com');
      expect(url?.disabled).toBe(true);
      const headerValue = container.querySelector<HTMLInputElement>(
        'input[placeholder="settings.tools.headerValuePlaceholder"]',
      );
      expect(headerValue?.disabled).toBe(true);
    });
  });

  it('masks a saved API header value with a replace-to-change placeholder', async () => {
    const saved = JSON.parse(JSON.stringify(apiTool)) as APIToolType;
    saved.config.actions.list.headers.properties.Accept.has_value = true;
    await render(saved);
    await act(async () => {
      (
        container.querySelector(
          'button[aria-expanded][aria-controls]',
        ) as HTMLElement
      ).click();
    });
    const masked = container.querySelector<HTMLInputElement>(
      'input[placeholder="settings.tools.savedSecretPlaceholder"]',
    );
    expect(masked).not.toBeNull();
    expect(masked?.type).toBe('password');
    expect(masked?.value).toBe('');
  });

  it('shows a non-2xx save response as a destructive Alert', async () => {
    updateTool.mockResolvedValue({
      ok: false,
      status: 403,
      json: () => Promise.resolve({ success: false, message: 'Forbidden' }),
    });
    const goBack = vi.fn();
    await act(async () => {
      root.render(
        <ToolConfig
          tool={{ ...userTool, customName: '' }}
          setTool={() => {}}
          handleGoBack={goBack}
        />,
      );
    });
    const name = container.querySelector<HTMLInputElement>(
      '[data-slot="setting-row"] input',
    );
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set?.call(name, 'Renamed');
      name?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      buttonByText('settings.tools.save')?.click();
    });
    expect(
      container.querySelector<HTMLElement>('[role="alert"]')?.textContent,
    ).toBe('settings.tools.saveFailed');
    expect(goBack).not.toHaveBeenCalled();
  });

  describe('permissions', () => {
    const P = 'settings.connectors.permission';
    const memory = {
      ...userTool,
      name: 'memory',
      actions: [
        { ...userTool.actions[0], name: 'memory_view', access: 'read' },
        {
          ...userTool.actions[0],
          name: 'memory_create',
          access: 'write',
          require_approval: true,
        },
        {
          ...userTool.actions[0],
          name: 'memory_delete',
          access: 'write',
          require_approval: true,
        },
      ],
    } as unknown as UserToolType;
    let current: UserToolType | APIToolType;
    // ToolConfig is controlled: keep the tool it hands back.
    const renderLive = async (tool: UserToolType | APIToolType) => {
      current = tool;
      const setTool = (next: UserToolType | APIToolType) => {
        current = next;
        root.render(
          <ToolConfig tool={next} setTool={setTool} handleGoBack={() => {}} />,
        );
      };
      await act(async () => {
        root.render(
          <ToolConfig tool={tool} setTool={setTool} handleGoBack={() => {}} />,
        );
      });
    };
    const group = (access: 'read' | 'write') =>
      container.querySelector<HTMLElement>(`[data-access="${access}"]`)!;
    const choice = (access: 'read' | 'write', permission: string) =>
      group(access).querySelector<HTMLButtonElement>(
        `[data-permission="${permission}"]`,
      )!;
    const rowSelects = (access: 'read' | 'write') =>
      group(access).querySelectorAll(
        `[data-slot="select-trigger"][aria-label="${P}.label"]`,
      );

    const search = () =>
      container.querySelector<HTMLInputElement>('input[data-shape="pill"]');
    const filter = (value: string) =>
      act(async () => {
        Object.getOwnPropertyDescriptor(
          HTMLInputElement.prototype,
          'value',
        )?.set?.call(search(), value);
        search()!.dispatchEvent(new Event('input', { bubbles: true }));
      });
    it.each([userTool, apiTool])(
      'gives a lone action a row permission without search or a tally ($name)',
      async (tool) => {
        await renderLive(tool);
        expect(search()).toBeNull();
        expect(group('write').querySelector('[data-slot="count"]')).toBeNull();
        expect(choice('write', 'customize')).toBeNull();
        expect(rowSelects('write')).toHaveLength(1);
        await selectOption(rowSelects('write')[0], P + '.off');
        expect(
          group('write')
            .querySelector('button[aria-expanded]')
            ?.getAttribute('aria-expanded'),
        ).toBe('false');
      },
    );
    it('keeps a valid separator-only action name visible on the disclosure', async () => {
      const action = { ...apiTool.config.actions.list, name: '_-_' };
      await renderLive({
        ...apiTool,
        config: { actions: { [action.name]: action } },
      });
      expect(
        group('write').querySelector('button[aria-expanded]')?.textContent,
      ).toContain(action.name);
    });
    it('uses the entire group for mixed state and bulk edits, including hidden actions', async () => {
      await renderLive({
        ...memory,
        actions: [
          memory.actions[2],
          memory.actions[0],
          { ...memory.actions[1], require_approval: false },
        ],
      });
      await filter('  memory create ');
      expect(choice('write', 'customize').getAttribute('data-state')).toBe(
        'on',
      );
      expect(rowSelects('write')).toHaveLength(1);
      expect(group('write').textContent).toContain(
        'settings.tools.filteredGroup',
      );
      await act(async () =>
        group('write')
          .querySelector<HTMLButtonElement>('button[aria-expanded]')!
          .click(),
      );
      expect(
        buttonByText('settings.tools.save')!.hasAttribute('disabled'),
      ).toBe(true);
      await act(async () => choice('write', 'off').click());
      await act(async () => choice('write', 'customize').click());
      await selectOption(rowSelects('write')[0], P + '.ask');
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(updateTool.mock.calls[0][0].actions).toMatchObject([
        { name: 'memory_delete', active: false, require_approval: false },
        { name: 'memory_view', active: true },
        { name: 'memory_create', active: true, require_approval: true },
      ]);
      await filter('no match');
      expect(container.textContent).toContain('settings.tools.noActionsMatch');
      expect(search()).not.toBeNull();
    });
    const pair = {
      ...apiTool,
      config: {
        actions: {
          list: apiTool.config.actions.list,
          get_one: {
            ...apiTool.config.actions.list,
            name: 'get_one',
            method: 'GET' as const,
            url: 'https://example.com/unique',
          },
        },
      },
    };
    it('groups by method after an edit and keeps search available for two singletons', async () => {
      await renderLive(pair);
      expect(search()).not.toBeNull();
      expect(rowSelects('read')).toHaveLength(1);
      expect(rowSelects('write')).toHaveLength(1);
      await filter('unique');
      expect(group('write')).toBeNull();
      await filter('');
      await act(async () =>
        group('read')
          .querySelector<HTMLButtonElement>('button[aria-expanded]')!
          .click(),
      );
      await selectOption(
        group('read').querySelector('fieldset [data-slot="select-trigger"]')!,
        'POST',
      );
      expect(group('read')).toBeNull();
      expect(choice('write', 'customize')).not.toBeNull();
      expect((current as APIToolType).config.actions.get_one.method).toBe(
        'POST',
      );
    });
    it('clears a stale search after removing one of two actions', async () => {
      await renderLive(pair);
      await filter('unique');
      await act(async () =>
        group('read')
          .querySelector<HTMLButtonElement>(
            '[aria-label="settings.tools.deleteAction"]',
          )!
          .click(),
      );
      await act(async () => {
        await confirm.props!.handleSubmit();
      });
      expect(search()).toBeNull();
      expect(group('write').textContent).toContain('List');
      await renderLive(pair);
      expect(search()?.value).toBe('');
    });

    it('groups the actions as the drawer does, named in words', async () => {
      await renderLive(memory);
      expect(
        Array.from(container.querySelectorAll('h3')).map(titleWithCount),
      ).toEqual([
        'settings.connectors.capabilityPlain.read [undefined]',
        'settings.connectors.capabilityPlain.write [2]',
      ]);
      expect(group('read').textContent).toContain('Memory view');
      expect(group('read').textContent).not.toContain('memory_view');
      expect(group('write').textContent).toContain('Memory create');
      // One vocabulary: no Approval or on/off switches.
      expect(container.querySelector('[role="switch"]')).toBeNull();
      expect(container.textContent).not.toContain('Approval');
      expect(choice('read', 'customize')).toBeNull();
      expect(rowSelects('read')[0].textContent).toBe(P + '.always');
      expect(choice('write', 'ask').getAttribute('data-state')).toBe('on');
    });

    it('sets a whole group, stored as active and require_approval', async () => {
      await renderLive(memory);
      await act(async () => choice('write', 'off').click());
      const actions = (current as UserToolType).actions;
      expect(
        actions.map((a) => [a.name, a.active, a.require_approval]),
      ).toEqual([
        ['memory_view', true, undefined],
        ['memory_create', false, false],
        ['memory_delete', false, false],
      ]);
      await selectOption(rowSelects('read')[0], P + '.ask');
      expect((current as UserToolType).actions[0]).toMatchObject({
        active: true,
        require_approval: true,
      });
    });

    it('shows each action its own choice only under Customize', async () => {
      await renderLive(memory);
      expect(rowSelects('write')).toHaveLength(0);
      await act(async () => choice('write', 'customize').click());
      expect(rowSelects('write')).toHaveLength(2);
      expect(rowSelects('read')).toHaveLength(1);
    });

    it('opens on Customize when a group disagrees', async () => {
      await renderLive({
        ...memory,
        actions: [
          memory.actions[1],
          { ...memory.actions[2], require_approval: false },
        ],
      } as UserToolType);
      expect(choice('write', 'customize').getAttribute('data-state')).toBe(
        'on',
      );
      expect(rowSelects('write')).toHaveLength(2);
    });

    it("classes an API tool's actions by method", async () => {
      await renderLive(apiTool);
      expect(container.querySelector('[data-access="read"]')).toBeNull();
      expect(group('write').textContent).toContain('List');
      await selectOption(rowSelects('write')[0], P + '.ask');
      expect(
        (current as APIToolType).config.actions.list.require_approval,
      ).toBe(true);
    });

    it('says who fills a parameter in: Let AI decide or Always use', async () => {
      await renderLive(userTool);
      await act(async () => {
        (
          container.querySelector(
            'button[aria-expanded][aria-controls]',
          ) as HTMLElement
        ).click();
      });
      expect(container.textContent).toContain('settings.tools.filledBy');
      expect(container.textContent).not.toContain('settings.tools.filledByLLM');
      const trigger = container.querySelector<HTMLElement>(
        'table [role="combobox"]',
      )!;
      expect(trigger.textContent).toBe('settings.connectors.parameters.ai');
      await act(async () => {
        trigger.dispatchEvent(
          new PointerEvent('pointerdown', {
            bubbles: true,
            button: 0,
            pointerType: 'mouse',
          }),
        );
      });
      const fixed = Array.from(
        document.body.querySelectorAll<HTMLElement>('[role="option"]'),
      ).find((o) => o.textContent === 'settings.connectors.parameters.fixed')!;
      await act(async () => fixed.click());
      expect(
        (current as UserToolType).actions[0].parameters.properties.q,
      ).toMatchObject({ filled_by_llm: false, required: false });
    });
  });

  describe('API action fields', () => {
    let current: UserToolType | APIToolType;
    // The settings page keeps the tool in state, as Tools does.
    function Live({ initial }: { initial: UserToolType | APIToolType }) {
      const [tool, setTool] = useState(initial);
      current = tool;
      return (
        <ToolConfig tool={tool} setTool={setTool} handleGoBack={() => {}} />
      );
    }
    const headerValue = () =>
      container.querySelector<HTMLInputElement>(
        'input[placeholder="settings.tools.headerValuePlaceholder"]',
      )!;
    const setValue = (input: HTMLInputElement, value: string) => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set?.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    };
    const renderOpen = async (initial = apiTool) => {
      await act(async () => {
        root.render(<Live initial={initial} />);
      });
      await act(async () => {
        (
          container.querySelector(
            'button[aria-expanded][aria-controls]',
          ) as HTMLElement
        ).click();
      });
    };

    const pressEnter = (input: HTMLInputElement) =>
      act(async () => {
        input.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
        );
      });
    const newKey = () =>
      container.querySelector<HTMLInputElement>(
        'input[placeholder="settings.tools.propertyName"]',
      )!;
    const properties = () =>
      (current as APIToolType).config.actions.list.headers.properties;

    const withFixedValues = () => {
      const tool = structuredClone(apiTool);
      const { headers, query_params, body } = tool.config.actions.list;
      const masked = { ...headers.properties.Accept, has_value: true };
      headers.properties.Authorization = masked;
      query_params.properties.key = { ...masked };
      body.properties.limit = { ...headers.properties.Accept, value: 0 };
      return tool;
    };
    const parameterButtons = (action: 'rename' | 'remove' | 'add') =>
      container.querySelectorAll<HTMLButtonElement>(
        `button[aria-label="settings.tools.${action}Parameter"]`,
      );

    // An auth entry Import Spec adds: a fixed, required value nobody has filled in.
    const withImportedAuth = (patch: Record<string, unknown> = {}) => {
      const tool = structuredClone(apiTool);
      tool.config.actions.list.headers.properties.Authorization = {
        type: 'string',
        description: 'HTTP bearer token (bearerAuth). Enter: Bearer <token>',
        value: '',
        filled_by_llm: false,
        required: true,
        ...patch,
      };
      return tool;
    };
    const needsValueTag = () =>
      [...container.querySelectorAll('button[aria-expanded] *')].some(
        (el) => el.textContent === 'settings.tools.needsValue',
      );

    it('tags an action whose imported auth header is empty, until it has a value', async () => {
      await renderOpen(withImportedAuth());
      expect(needsValueTag()).toBe(true);

      const authValue = container.querySelectorAll<HTMLInputElement>(
        'input[placeholder="settings.tools.headerValuePlaceholder"]',
      )[1];
      await act(async () => setValue(authValue, 'Bearer abc'));
      expect(needsValueTag()).toBe(false);

      await act(async () => setValue(authValue, '  '));
      expect(needsValueTag()).toBe(true);
    });

    it.each([
      ['a saved value', { has_value: true }],
      ['a value', { value: 'Bearer abc' }],
      ['a value the model fills', { filled_by_llm: true }],
      ['an optional entry', { required: false }],
    ])('does not tag an action whose auth header has %s', async (_, patch) => {
      await renderOpen(withImportedAuth(patch));
      expect(needsValueTag()).toBe(false);
    });

    it('tags an empty imported query key too', async () => {
      const tool = withImportedAuth({ value: 'Bearer abc' });
      tool.config.actions.list.query_params.properties.api_key = {
        type: 'string',
        description: 'API key (queryKey).',
        value: '',
        filled_by_llm: false,
        required: true,
      };
      await renderOpen(tool);
      expect(needsValueTag()).toBe(true);
    });

    // A query key with no header beside it that needs a value, so the tag is the key's alone.
    const withQueryKey = (patch: Record<string, unknown> = {}) => {
      const tool = withImportedAuth({ value: 'Bearer abc' });
      tool.config.actions.list.query_params.properties.api_key = {
        type: 'string',
        description: 'API key (queryKey).',
        value: '',
        filled_by_llm: false,
        required: true,
        spec_required: true,
        ...patch,
      } as ParameterGroupType['properties'][string];
      return tool;
    };
    const queryKey = () =>
      (current as APIToolType).config.actions.list.query_params.properties
        .api_key;
    const filledBy = () =>
      [...container.querySelectorAll('table')]
        .find((table) => table.textContent?.includes('api_key'))!
        .querySelectorAll('[role="combobox"]')[1];

    it('tags an empty imported query key again when it goes to AI and back to Fixed', async () => {
      await renderOpen(withQueryKey());
      expect(needsValueTag()).toBe(true);

      await selectOption(filledBy(), 'settings.connectors.parameters.ai');
      expect(queryKey()).toMatchObject({ filled_by_llm: true, required: true });
      expect(needsValueTag()).toBe(false);

      await selectOption(filledBy(), 'settings.connectors.parameters.fixed');
      expect(queryKey()).toMatchObject({
        filled_by_llm: false,
        required: false,
        spec_required: true,
      });
      expect(needsValueTag()).toBe(true);

      // Saved with the config, so the server hands it back on the next load.
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(
        updateTool.mock.calls[0][0].config.actions.list.query_params.properties
          .api_key,
      ).toMatchObject({ required: false, spec_required: true });
    });

    it('keeps the marker on a renamed imported query key', async () => {
      await renderOpen(withQueryKey());
      await act(async () => parameterButtons('rename')[2].click());
      const input = container.querySelector<HTMLInputElement>(
        'input[aria-label="settings.tools.renameParameter"]',
      )!;
      await act(async () => setValue(input, 'key'));
      await pressEnter(input);

      expect(
        (current as APIToolType).config.actions.list.query_params.properties
          .key,
      ).toMatchObject({ spec_required: true, value: '' });
      expect(needsValueTag()).toBe(true);
    });

    it.each([
      ['an optional credential', { required: false, spec_required: undefined }],
      ['a saved value', { has_value: true }],
    ])(
      'does not tag an imported query key with %s, even after AI and back to Fixed',
      async (_, patch) => {
        await renderOpen(withQueryKey(patch));
        expect(needsValueTag()).toBe(false);

        await selectOption(filledBy(), 'settings.connectors.parameters.ai');
        await selectOption(filledBy(), 'settings.connectors.parameters.fixed');
        expect(needsValueTag()).toBe(false);
      },
    );

    it('does not tag a hand-added query field that goes to AI and back to Fixed', async () => {
      await renderOpen(withImportedAuth({ value: 'Bearer abc' }));
      await act(async () => parameterButtons('add')[1].click());
      await act(async () => setValue(newKey(), 'page'));
      await pressEnter(newKey());
      const page = () =>
        (current as APIToolType).config.actions.list.query_params.properties
          .page;
      expect(page()).toMatchObject({ filled_by_llm: false, required: false });
      expect(needsValueTag()).toBe(false);

      const pageFilledBy = () =>
        [...container.querySelectorAll('table')]
          .find((table) => table.textContent?.includes('page'))!
          .querySelectorAll('[role="combobox"]')[1];
      await selectOption(pageFilledBy(), 'settings.connectors.parameters.ai');
      await selectOption(
        pageFilledBy(),
        'settings.connectors.parameters.fixed',
      );
      expect(page()).toMatchObject({ filled_by_llm: false, required: false });
      expect(needsValueTag()).toBe(false);
    });

    it('sends the original key across repeated masked header and query renames', async () => {
      await renderOpen(withFixedValues());
      const rename = async (index: number, name: string) => {
        await act(async () => parameterButtons('rename')[index].click());
        const input = container.querySelector<HTMLInputElement>(
          'input[aria-label="settings.tools.renameParameter"]',
        )!;
        await act(async () => setValue(input, name));
        await pressEnter(input);
      };
      await rename(1, 'X-Temporary');
      await rename(1, 'X-New');
      await rename(2, 'new_query');
      await rename(3, 'new_body');
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      const action = updateTool.mock.calls[0][0].config.actions.list;
      expect(action.headers.properties['X-New']).toMatchObject({
        value: '',
        has_value: true,
        renamed_from: 'Authorization',
      });
      expect(action.query_params.properties.new_query).toMatchObject({
        value: '',
        has_value: true,
        renamed_from: 'key',
      });
      expect(action.body.properties.new_body).not.toHaveProperty(
        'renamed_from',
      );
    });

    it.each([
      ['team Owner', { access: 'admin', origin: 'team', team_role: 'owner' }],
      [
        'team Admin',
        { access: 'admin', workspace: { kind: 'team' }, team_role: 'admin' },
      ],
      ['team Editor', { access: 'editor', origin: 'team' }],
      ['personal owner', { access: 'owner', origin: 'own' }],
    ] as const)(
      'lets the %s set and rotate headers and manage populated keys',
      async (_, rights) => {
        await renderOpen({
          ...withFixedValues(),
          ...rights,
          allowed_actions: ['edit', 'edit_credentials'],
        });
        expect(parameterButtons('rename')).toHaveLength(4);
        expect(parameterButtons('remove')).toHaveLength(4);
        expect(headerValue().disabled).toBe(false);
        const saved = container.querySelectorAll<HTMLInputElement>(
          'table input[type="password"]',
        );
        expect(saved).toHaveLength(2);
        saved.forEach((input) => {
          expect(input.value).toBe('');
          expect(input.disabled).toBe(false);
        });
        await act(async () => setValue(headerValue(), 'json'));
        await act(async () => setValue(saved[0], 'rotated'));
        updateTool.mockResolvedValue({ ok: true });
        await act(async () => buttonByText('settings.tools.save')!.click());
        expect(
          updateTool.mock.calls[0][0].config.actions.list.headers.properties,
        ).toMatchObject({
          Accept: { value: 'json' },
          Authorization: { value: 'rotated' },
        });
      },
    );

    it.each([true, false])(
      'allows only empty header schema edits on personal shares (credential access %s)',
      async (credentials) => {
        const shared = {
          ...withFixedValues(),
          ownership: 'team',
          origin: 'shared',
          workspace: { kind: 'personal' },
          access: 'editor',
          allowed_actions: credentials
            ? ['edit', 'edit_credentials']
            : ['edit'],
        } as const;
        await renderOpen(shared);
        expect(headerValue().disabled).toBe(true);
        container
          .querySelectorAll<HTMLInputElement>(
            'table input[type="password"], table input[value="0"]',
          )
          .forEach((input) => expect(input.disabled).toBe(true));
        expect(parameterButtons('rename')).toHaveLength(1);
        expect(parameterButtons('remove')).toHaveLength(1);
        expect(parameterButtons('add')).toHaveLength(3);
        await act(async () => parameterButtons('rename')[0].click());
        const input = container.querySelector<HTMLInputElement>(
          'input[value="Accept"]',
        )!;
        await act(async () => setValue(input, 'X-Empty'));
        await pressEnter(input);
        expect(properties()).toHaveProperty('X-Empty');
        await act(async () => parameterButtons('remove')[0].click());
        await act(async () => parameterButtons('add')[0].click());
        await act(async () => setValue(newKey(), 'X-New'));
        await pressEnter(newKey());
        expect(Object.keys(properties())).toEqual(['Authorization', 'X-New']);
        expect(headerValue().disabled).toBe(true);
      },
    );

    it('keeps API parameter schema and values read-only for a team Viewer', async () => {
      const viewer = {
        ...withFixedValues(),
        origin: 'team',
        access: 'viewer' as const,
        allowed_actions: ['use'],
      };
      await renderOpen(viewer);
      expect(parameterButtons('add')).toHaveLength(0);
      expect(parameterButtons('rename')).toHaveLength(0);
      expect(parameterButtons('remove')).toHaveLength(0);
      expect(container.querySelector('table input:enabled')).toBeNull();
      expect(buttonByText('settings.tools.save')).toBeUndefined();
    });

    it('keeps the pending parameter when deleting the other action in a group', async () => {
      const list = apiTool.config.actions.list;
      const other = { ...list, name: 'other' };
      await renderOpen({ ...apiTool, config: { actions: { list, other } } });
      await act(async () => buttonByText('settings.tools.add')!.click());
      const input = newKey();
      await act(async () => setValue(input, 'Pending'));
      const remove = container.querySelectorAll<HTMLButtonElement>(
        '[aria-label="settings.tools.deleteAction"]',
      );
      await act(async () => remove[1].click());
      await act(async () => {
        await confirm.props!.handleSubmit();
      });
      expect(Object.keys((current as APIToolType).config.actions)).toEqual([
        'list',
      ]);
      expect(newKey()).toBe(input);
      expect(input.value).toBe('Pending');
      await pressEnter(input);
      expect(properties()).toHaveProperty('Pending');
    });

    it('refuses trimmed duplicates on add and rename without losing either value', async () => {
      await renderOpen();
      await act(async () => setValue(headerValue(), 'original'));
      await act(async () => buttonByText('settings.tools.add')!.click());
      const key = newKey();
      await act(async () => setValue(key, ' Accept '));
      await pressEnter(key);
      expect(container.querySelector('[role="alert"]')?.textContent).toBe(
        'settings.tools.parameterAlreadyExists',
      );
      expect(newKey()).toBe(key);
      expect(properties().Accept.value).toBe('original');
      await act(async () => setValue(key, ' Second '));
      await pressEnter(key);
      expect(Object.keys(properties())).toEqual(['Accept', 'Second']);
      const second = container.querySelectorAll<HTMLButtonElement>(
        'button[aria-label="settings.tools.renameParameter"]',
      )[1];
      await act(async () => second.click());
      const renamed = container.querySelector<HTMLInputElement>(
        'input[value="Second"]',
      )!;
      await act(async () => setValue(renamed, ' Accept '));
      await pressEnter(renamed);
      expect(container.querySelector('[role="alert"]')?.textContent).toBe(
        'settings.tools.parameterAlreadyExists',
      );
      expect(properties().Accept.value).toBe('original');
      expect(properties().Second.value).toBe('');
      await act(async () => setValue(renamed, 'Final'));
      await pressEnter(renamed);
      expect(Object.keys(properties())).toEqual(['Accept', 'Final']);
      expect(container.querySelector('[role="alert"]')).toBeNull();
    });

    it('can cancel a duplicate and reuse a key in another section', async () => {
      await renderOpen();
      await act(async () => buttonByText('settings.tools.add')!.click());
      await act(async () => setValue(newKey(), 'Accept'));
      await pressEnter(newKey());
      await act(async () => buttonByText('settings.tools.cancel')!.click());
      expect(newKey()).toBeNull();
      expect(container.querySelector('[role="alert"]')).toBeNull();
      const addButtons = Array.from(
        container.querySelectorAll('button'),
      ).filter((b) => b.textContent === 'settings.tools.add');
      await act(async () => addButtons[1].click());
      await act(async () => setValue(newKey(), 'Accept'));
      await pressEnter(newKey());
      expect(
        (current as APIToolType).config.actions.list.query_params.properties,
      ).toHaveProperty('Accept');
      expect(properties()).toHaveProperty('Accept');
    });

    it('keeps a unique target per API disclosure across groups, sorting and filtering', async () => {
      const list = apiTool.config.actions.list;
      const read = { ...list, name: 'read', method: 'GET' as const };
      const extra = {
        ...list,
        name: 'extra',
        description: 'Another operation',
      };
      await render({ ...apiTool, config: { actions: { list, read, extra } } });
      const toggles = () =>
        Array.from(
          container.querySelectorAll<HTMLButtonElement>(
            'button[aria-expanded][aria-controls]:not([role="combobox"])',
          ),
        ).filter((b) => b.getAttribute('aria-haspopup') == null);
      const checkTargets = (count: number) => {
        expect(toggles()).toHaveLength(count);
        for (const toggle of toggles()) {
          const id = toggle.getAttribute('aria-controls');
          expect(container.querySelectorAll(`[id="${id}"]`)).toHaveLength(1);
        }
        return toggles()
          .find((b) => b.textContent?.includes('POSTList'))!
          .getAttribute('aria-controls');
      };
      const target = checkTargets(3);
      const search = container.querySelector<HTMLInputElement>(
        'input[data-shape="pill"]',
      )!;
      await act(async () => setValue(search, 'list things'));
      expect(checkTargets(2)).toBe(target);
      await act(async () => setValue(search, ''));
      await render({ ...apiTool, config: { actions: { extra, read, list } } });
      expect(checkTargets(3)).toBe(target);
    });

    it('keeps one labelled set of fields, explicit rename, and add controls outside empty tables', async () => {
      await renderOpen();
      expect(container.querySelectorAll('table')).toHaveLength(1);
      expect(container.querySelectorAll('table input')).toHaveLength(2);
      expect(
        container.querySelectorAll('table input[aria-label]'),
      ).toHaveLength(2);
      expect(
        container.querySelectorAll(
          'button[aria-label="settings.tools.addParameter"]',
        ),
      ).toHaveLength(3);
      expect(container.querySelector('table')?.className).toContain('min-w-0');
      expect(container.querySelector('table')?.getAttribute('aria-label')).toBe(
        'settings.tools.headers',
      );
      const rename = container.querySelector<HTMLButtonElement>(
        '[aria-label="settings.tools.renameParameter"]',
      )!;
      await act(async () => rename.focus());
      expect(rename.isConnected).toBe(true);
      await act(async () => rename.click());
      const key = container.querySelector<HTMLInputElement>(
        'input[value="Accept"]',
      )!;
      expect(document.activeElement).toBe(key);
      await act(async () => setValue(key, 'Accept2'));
      await act(async () => {
        key.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
      });
      expect(properties()).toHaveProperty('Accept');
      expect(container.querySelector('input[value="Accept2"]')).toBeNull();
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>(
            '[aria-label="settings.tools.removeParameter"]',
          )!
          .click(),
      );
      expect(properties()).toEqual({});
      expect(container.querySelector('table')).toBeNull();
    });

    it('persists body, query and header edits alongside encoding rules', async () => {
      const list = apiTool.config.actions.list;
      const param = { ...list.headers.properties.Accept, value: 'sample' };
      const initial: APIToolType = {
        ...apiTool,
        config: {
          actions: {
            list: {
              ...list,
              body: { type: 'object', properties: { title: param } },
              query_params: {
                type: 'object',
                properties: { q: { ...param, has_value: true, value: '' } },
              },
              body_encoding_rules: { title: { style: 'form' } },
            },
          },
        },
      };
      await act(async () => root.render(<Live initial={initial} />));
      await act(async () =>
        container
          .querySelector<HTMLButtonElement>(
            'button[aria-controls][aria-expanded]',
          )!
          .click(),
      );
      const tables = container.querySelectorAll('table');
      expect(tables).toHaveLength(3);
      for (const table of tables) {
        expect(table.querySelectorAll('input:not([aria-label])')).toHaveLength(
          0,
        );
        expect(
          table.querySelector('th')?.style.getPropertyValue('--cell-width'),
        ).toBe('14rem');
      }
      const type = tables[1].querySelector('[data-slot="select-trigger"]')!;
      expect(type.textContent).toBe('settings.tools.parameterTypes.string');
      await selectOption(type, 'settings.tools.parameterTypes.integer');
      const password = tables[1].querySelector<HTMLInputElement>(
        'input[type="password"]',
      )!;
      expect(password.placeholder).toBe(
        'settings.tools.savedSecretPlaceholder',
      );
      await act(async () => setValue(headerValue(), 'application/json'));
      await act(async () => setValue(password, 'replacement'));
      await act(async () =>
        setValue(
          tables[2].querySelector<HTMLInputElement>('input[value="sample"]')!,
          'new title',
        ),
      );
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(updateTool.mock.calls[0][0].config.actions.list).toMatchObject({
        headers: { properties: { Accept: { value: 'application/json' } } },
        query_params: {
          properties: { q: { value: 'replacement', type: 'integer' } },
        },
        body: { properties: { title: { value: 'new title' } } },
        body_encoding_rules: { title: { style: 'form' } },
      });
    });

    it('saves typed JSON values and keeps the imported schema when reopened', async () => {
      const tool = structuredClone(apiTool);
      const field = { description: '', value: '', filled_by_llm: false };
      tool.config.actions.list.body.properties = {
        score: { ...field, type: 'number' },
        enabled: { ...field, type: 'boolean' },
        ids: { ...field, type: 'array', items: { type: 'integer' } },
        record: {
          ...field,
          type: 'object',
          properties: { id: { type: 'integer' } },
          required: ['id'],
        },
      };
      const rows = () =>
        Array.from(container.querySelectorAll('table'))
          .at(-1)!
          .querySelectorAll('tbody tr');
      const value = (row: Element) => row.querySelectorAll('input')[1];
      await renderOpen(tool);
      const inputs = ['1.25', 'false', '[0,2]', '{"id":0}'];
      for (const [i, row] of Array.from(rows()).entries()) {
        const kind = ['number', 'boolean', 'array', 'object'][i];
        expect(row.textContent).toContain(
          'settings.tools.parameterTypes.' + kind,
        );
        await act(async () => setValue(value(row), inputs[i]));
      }
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      const saved = updateTool.mock.calls[0][0];
      expect(saved.config.actions.list.body.properties).toMatchObject({
        score: { value: 1.25 },
        enabled: { value: false },
        ids: { value: [0, 2], items: { type: 'integer' } },
        record: { value: { id: 0 }, required: ['id'] },
      });
      await act(async () => root.render(null));
      await renderOpen(saved);
      expect(Array.from(rows(), (row) => value(row).value)).toEqual(inputs);
    });

    it('keeps child requirements separate when renaming a model-supplied object', async () => {
      const tool = structuredClone(apiTool);
      tool.config.actions.list.body.properties = {
        record: {
          type: 'object',
          properties: { id: { type: 'integer' } },
          required: ['id'],
          value: '',
          description: '',
          filled_by_llm: false,
        },
      };
      await renderOpen(tool);
      const table = Array.from(container.querySelectorAll('table')).at(-1)!;
      await selectOption(
        table.querySelectorAll('[role="combobox"]')[1],
        'settings.connectors.parameters.ai',
      );
      const rename = table.querySelector<HTMLButtonElement>(
        'button[aria-label="settings.tools.renameParameter"]',
      )!;
      await act(async () => rename.click());
      const input = table.querySelector<HTMLInputElement>(
        'input[aria-label="settings.tools.renameParameter"]',
      )!;
      await act(async () => setValue(input, 'renamed'));
      await pressEnter(input);
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(
        updateTool.mock.calls[0][0].config.actions.list.body,
      ).toMatchObject({
        required: ['renamed'],
        properties: { renamed: { required: ['id'], filled_by_llm: true } },
      });
    });

    it('keeps an untouched legacy default when switching to AI', async () => {
      const tool = structuredClone(apiTool);
      tool.config.actions.list.body.properties = {
        profile: {
          description: '',
          type: 'object',
          value: 'legacy',
          filled_by_llm: false,
        },
      };
      await renderOpen(tool);
      const table = Array.from(container.querySelectorAll('table')).at(-1)!;
      await selectOption(
        table.querySelectorAll('[role="combobox"]')[1],
        'settings.connectors.parameters.ai',
      );
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(
        updateTool.mock.calls[0][0].config.actions.list.body.properties.profile,
      ).toMatchObject({ filled_by_llm: true, value: 'legacy' });
    });

    it.each([
      ['integer', 'abc'],
      ['integer', '1.5'],
      ['number', '9007199254740993'],
      ['object', '{"id":9007199254740993}'],
      ['array', '[1e400]'],
    ] as const)('rejects invalid or unsafe %s text %s', async (type, text) => {
      const tool = structuredClone(apiTool);
      tool.config.actions.list.body.properties = {
        data: { description: '', type, value: '', filled_by_llm: false },
      };
      await renderOpen(tool);
      const table = Array.from(container.querySelectorAll('table')).at(-1)!;
      const input = table.querySelectorAll('input')[1];
      await act(async () => setValue(input, text));
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(updateTool).not.toHaveBeenCalled();
      expect(input.getAttribute('aria-invalid')).toBe('true');
    });

    it('lets an owner edit a different field without rewriting legacy body values', async () => {
      const tool = structuredClone(apiTool);
      const field = { description: '', filled_by_llm: false };
      tool.config.actions.list.body.properties = {
        profile: { ...field, type: 'object', value: 'legacy' },
        enabled: { ...field, type: 'boolean', value: 'false' },
      };
      await renderOpen(tool);
      await act(async () => setValue(headerValue(), 'application/json'));
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(updateTool.mock.calls[0][0].config.actions.list).toMatchObject({
        headers: { properties: { Accept: { value: 'application/json' } } },
        body: tool.config.actions.list.body,
      });
    });

    it('keeps locked body values byte-for-byte when an editor changes the schema', async () => {
      const tool = structuredClone(apiTool);
      const field = { description: '', filled_by_llm: false };
      tool.config.actions.list.body.properties = {
        count: { ...field, type: 'integer', value: '7' },
        profile: { ...field, type: 'object', value: 'legacy' },
        ids: { ...field, type: 'array', value: [1] },
      };
      const shared = {
        ...tool,
        origin: 'shared',
        access: 'editor' as const,
        allowed_actions: ['edit'],
      };
      await renderOpen(shared);
      const rows = Array.from(container.querySelectorAll('table'))
        .at(-1)!
        .querySelectorAll('tbody tr');
      expect(rows[0].querySelectorAll('input')[1].disabled).toBe(true);
      await selectOption(
        rows[0].querySelector('[data-slot="select-trigger"]')!,
        'settings.tools.parameterTypes.number',
      );
      await selectOption(
        rows[2].querySelector('[data-slot="select-trigger"]')!,
        'settings.tools.parameterTypes.string',
      );
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(
        updateTool.mock.calls[0][0].config.actions.list.body.properties,
      ).toMatchObject({
        count: { type: 'number', value: '7' },
        profile: { value: 'legacy' },
        ids: { type: 'string', value: [1] },
      });
    });

    it.each([
      ['string', 'hello', 'boolean', ''],
      ['string', 'false', 'boolean', false],
      ['number', 7, 'integer', 7],
    ] as const)(
      'changes a model-filled %s with default %s into a %s',
      async (type, initial, target, expected) => {
        const tool = structuredClone(apiTool);
        tool.config.actions.list.body.properties = {
          enabled: {
            description: '',
            type,
            value: initial,
            filled_by_llm: true,
          },
        };
        await renderOpen(tool);
        const row = Array.from(container.querySelectorAll('table'))
          .at(-1)!
          .querySelector('tbody tr')!;
        await selectOption(
          row.querySelector('[data-slot="select-trigger"]')!,
          `settings.tools.parameterTypes.${target}`,
        );
        updateTool.mockResolvedValue({ ok: true });
        await act(async () => buttonByText('settings.tools.save')!.click());
        expect(
          updateTool.mock.calls[0][0].config.actions.list.body.properties
            .enabled,
        ).toMatchObject({
          type: target,
          value: expected,
          filled_by_llm: true,
        });
      },
    );

    it('rejects a mismatched fixed value and clears stale schema on a type change', async () => {
      const tool = structuredClone(apiTool);
      tool.config.actions.list.body.properties = {
        ids: {
          type: 'array',
          items: { type: 'integer' },
          value: '',
          description: '',
          filled_by_llm: false,
        },
      };
      await renderOpen(tool);
      const row = Array.from(container.querySelectorAll('table'))
        .at(-1)!
        .querySelector('tbody tr')!;
      const input = row.querySelectorAll('input')[1];
      await act(async () => setValue(input, '{}'));
      await act(async () => buttonByText('settings.tools.save')!.click());
      expect(updateTool).not.toHaveBeenCalled();
      expect(input.getAttribute('aria-invalid')).toBe('true');
      await selectOption(
        row.querySelector('[data-slot="select-trigger"]')!,
        'settings.tools.parameterTypes.object',
      );
      updateTool.mockResolvedValue({ ok: true });
      await act(async () => buttonByText('settings.tools.save')!.click());
      const field =
        updateTool.mock.calls[0][0].config.actions.list.body.properties.ids;
      expect(field).toMatchObject({ type: 'object', value: {} });
      expect(field).not.toHaveProperty('items');
    });

    it('settles when two edits land in one commit', async () => {
      await renderOpen();
      const input = headerValue();
      let renders = 0;
      const observer = new MutationObserver(() => renders++);
      observer.observe(input, { attributes: true, attributeFilter: ['value'] });
      // Outside act, so React schedules as in a browser and fast typing can
      // batch two keystrokes before the effects of the first one run.
      Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: false });
      try {
        setValue(input, 'a');
        setValue(input, 'ab');
        await new Promise((resolve) => setTimeout(resolve, 300));
      } finally {
        observer.disconnect();
        Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
      }
      expect(renders).toBeLessThan(5);
      expect(headerValue().value).toBe('ab');
    });

    it('keeps every character typed into a header value', async () => {
      await renderOpen();
      for (const value of ['a', 'ap', 'app', 'appl']) {
        await act(async () => setValue(headerValue(), value));
      }
      expect(headerValue().value).toBe('appl');
      expect(
        (current as APIToolType).config.actions.list.headers.properties.Accept
          .value,
      ).toBe('appl');
    });
  });
});
