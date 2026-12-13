import { configureStore } from '@reduxjs/toolkit';
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts?.count !== undefined
        ? `${key}:${opts.count}`
        : opts?.group
          ? `${key}(${opts.group})`
          : key,
  }),
}));

const connectors = vi.hoisted(() => ({
  setToolPermissions: vi.fn(),
  setToolParameters: vi.fn(),
}));
vi.mock('../api/services/connectorsService', () => ({ default: connectors }));

import actionToastReducer from '../notifications/actionToastSlice';
import ToolPermissions from './ToolPermissions';
import type { ActionParameter, ConnectionTool } from './types';

/** A heading as "title [count]": SectionHeader draws the count in its own span. */
const titleWithCount = (h: Element | null | undefined) =>
  h
    ? `${h.firstChild?.textContent} [${h.querySelector('[data-slot="count"]')?.textContent}]`
    : undefined;

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const action = (
  name: string,
  access: 'read' | 'write',
  permission: 'always' | 'ask' | 'off',
  parameters: ActionParameter[] = [],
) => ({ name, access, permission, description: `Does ${name}.`, parameters });

const param = (
  name: string,
  fixed: boolean,
  value: ActionParameter['value'] = null,
): ActionParameter => ({
  name,
  description: `The ${name}.`,
  type: 'string',
  required: false,
  fixed,
  value,
});

const tool = (actions: ReturnType<typeof action>[]): ConnectionTool =>
  ({
    id: 'tool-1',
    name: 'mcp_tool',
    display_name: 'Linear',
    status: true,
    credential_mode: 'owner',
    actions,
  }) as ConnectionTool;

const MANY_READS = Array.from({ length: 8 }, (_, i) =>
  action(`get_issue_${i}`, 'read', 'always'),
);

describe('ToolPermissions', () => {
  let container: HTMLDivElement;
  let root: Root;
  const store = () =>
    configureStore({
      reducer: {
        actionToast: actionToastReducer,
        preference: (state = { token: null }) => state,
      },
    });

  beforeEach(() => {
    connectors.setToolPermissions.mockReset();
    connectors.setToolParameters.mockReset();
    connectors.setToolPermissions.mockImplementation(async () => ({
      success: true,
      tool: tool([]),
    }));
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  let lastStore: ReturnType<typeof store> | null = null;
  const toastMessage = () =>
    (
      lastStore!.getState() as {
        actionToast: { current: { message: string } | null };
      }
    ).actionToast.current?.message;
  const render = async (
    value: ConnectionTool,
    children?: ReactNode,
    groupHeadingAs?: 'h4' | 'h5' | 'h6',
    readOnly = false,
  ) => {
    const s = store();
    lastStore = s;
    await act(async () => {
      root.render(
        <Provider store={s}>
          <ToolPermissions
            connectionId="conn-1"
            tool={value}
            groupHeadingAs={groupHeadingAs}
            readOnly={readOnly}
          >
            {children}
          </ToolPermissions>
        </Provider>,
      );
    });
  };

  const group = (access: 'read' | 'write') =>
    container.querySelector<HTMLElement>(`[data-access="${access}"]`)!;
  const choice = (access: 'read' | 'write', permission: string) =>
    group(access).querySelector<HTMLButtonElement>(
      `[data-permission="${permission}"]`,
    )!;
  const customize = async (access: 'read' | 'write') =>
    act(async () => choice(access, 'customize').click());
  const rowSelect = (label: string) =>
    Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="select-trigger"]'),
    ).find(
      (el) =>
        el
          .getAttribute('aria-label')
          ?.startsWith('settings.connectors.permission.label') &&
        el.closest('li')?.textContent?.includes(label),
    );

  it('titles each group with its count, not an eyebrow', async () => {
    await render(
      tool([
        action('get_issue', 'read', 'always'),
        action('b', 'write', 'ask'),
      ]),
    );
    const titles = Array.from(container.querySelectorAll('h4')).map(
      titleWithCount,
    );
    expect(titles).toEqual([
      'settings.connectors.capabilityPlain.read [1]',
      'settings.connectors.capabilityPlain.write [1]',
    ]);
    expect(container.querySelector('h4')?.className).not.toContain('uppercase');
    expect(container.textContent).not.toContain(
      'settings.connectors.permission.actionCount',
    );
  });

  it('takes the heading level of the surface it sits in', async () => {
    await render(tool([action('b', 'write', 'ask')]), undefined, 'h6');
    expect(container.querySelector('h4')).toBeNull();
    expect(titleWithCount(container.querySelector('h6'))).toBe(
      'settings.connectors.capabilityPlain.write [1]',
    );
  });

  describe('read-only action inspection', () => {
    const inspection = (access: 'read' | 'write') =>
      group(access).querySelector<HTMLButtonElement>('button[aria-controls]')!;
    const panelFor = (trigger: HTMLButtonElement) =>
      document.getElementById(trigger.getAttribute('aria-controls')!)!;

    afterEach(() => {
      expect(connectors.setToolPermissions).not.toHaveBeenCalled();
      expect(connectors.setToolParameters).not.toHaveBeenCalled();
      expect(
        container.querySelector(
          '[data-permission], [data-parameter], input, [role="combobox"]',
        ),
      ).toBeNull();
    });

    it.each(['always', 'ask', 'off'] as const)(
      'summarizes %s and lets a Viewer inspect each group separately',
      async (value) => {
        await render(
          tool([
            action('get_issue', 'read', value, [
              param('secret', true, 'private-value'),
            ]),
            action('list_issues', 'read', value),
            action('create_issue', 'write', 'ask'),
          ]),
          undefined,
          'h6',
          true,
        );
        expect(titleWithCount(group('read').querySelector('h6'))).toBe(
          'settings.connectors.capabilityPlain.read [2]',
        );
        const summary = `settings.connectors.permission.summary.${value}`;
        expect(group('read').textContent).toContain(summary);
        const read = inspection('read');
        const write = inspection('write');
        for (const [access, toggle] of [
          ['read', read],
          ['write', write],
        ] as const) {
          expect(toggle.textContent).toBe(
            'settings.connectors.permission.viewActions',
          );
          expect(toggle.getAttribute('aria-label')).toBe(
            `settings.connectors.permission.viewActionsFor(settings.connectors.capabilityPlain.${access})`,
          );
          expect(toggle.getAttribute('aria-expanded')).toBe('false');
          expect(panelFor(toggle).hasAttribute('inert')).toBe(true);
          expect(toggle.tabIndex).toBe(0);
          expect(toggle.disabled).toBe(false);
        }
        expect(panelFor(read)).not.toBe(panelFor(write));
        await act(async () => {
          read.focus();
          read.click();
        });
        expect(document.activeElement).toBe(read);
        expect(panelFor(read).hasAttribute('inert')).toBe(false);
        expect(panelFor(read).textContent).toContain('Get issue');
        expect(panelFor(read).textContent).toContain('Does list_issues.');
        expect(panelFor(write).hasAttribute('inert')).toBe(true);
        expect(container.innerHTML).not.toContain('private-value');
        expect(container.textContent).not.toContain(
          'settings.connectors.parameters',
        );
        await act(async () => read.click());
        expect(panelFor(read).hasAttribute('inert')).toBe(true);
        expect(group('read').textContent).toContain(summary);
      },
    );

    it('opens mixed choices as text and identifies flagged actions without exposing parameters', async () => {
      const longName = 'review_' + 'very_long_name_'.repeat(20) + 'issue';
      const flagged = {
        ...action(longName, 'write', 'ask', [
          param('chat_id', true, 'private-value'),
        ]),
        injection: { p: 0.83, scorer: 'fixture' },
      };
      await render(
        tool([flagged, action('post_issue', 'write', 'off')]),
        undefined,
        'h6',
        true,
      );
      const toggle = inspection('write');
      expect(toggle.getAttribute('aria-expanded')).toBe('true');
      const panel = panelFor(toggle);
      expect(panel.hasAttribute('inert')).toBe(false);
      expect(group('write').textContent).not.toContain(
        'settings.connectors.permission.summary',
      );
      const rows = panel.querySelectorAll('li');
      expect(rows).toHaveLength(2);
      expect(rows[0].querySelector('p')?.title).toBe(longName);
      expect(rows[0].textContent).toContain(
        'settings.connectors.permission.ask',
      );
      expect(rows[1].textContent).toContain(
        'settings.connectors.permission.off',
      );
      expect(rows[0].textContent).toContain(
        'settings.connectors.injection.flagged',
      );
      expect(rows[1].textContent).not.toContain(
        'settings.connectors.injection.flagged',
      );
      expect(
        container.querySelector('[data-testid="tool-injection-warning"]')
          ?.textContent,
      ).toBe('settings.connectors.injection.readOnlyNotice:1');
      expect(container.innerHTML).not.toContain('private-value');
      expect(container.textContent).not.toContain('chat_id');
      await act(async () => toggle.click());
      expect(panel.hasAttribute('inert')).toBe(true);
    });
  });

  it('opens the parameters with a toggle named for its action', async () => {
    await render(
      tool([
        action('telegram_send_message', 'write', 'ask', [param('text', false)]),
      ]),
    );
    await customize('write');
    const toggle = button('settings.connectors.parameters.show');
    expect(toggle.getAttribute('aria-label')).toBe(
      'settings.connectors.parameters.showFor',
    );
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    await act(async () => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(container.querySelector('[data-parameter="text"]')).not.toBeNull();
  });

  it('sets every read at once', async () => {
    await render(tool([...MANY_READS, action('create_issue', 'write', 'ask')]));
    await act(async () => choice('read', 'ask').click());
    expect(connectors.setToolPermissions).toHaveBeenCalledWith(
      'conn-1',
      'tool-1',
      Object.fromEntries(MANY_READS.map((a) => [a.name, 'ask'])),
      null,
    );
    expect(choice('read', 'ask').getAttribute('data-state')).toBe('on');
    // Writes are untouched.
    expect(choice('write', 'ask').getAttribute('data-state')).toBe('on');
  });

  it('presses Customize and lists each action when they differ', async () => {
    await render(
      tool([
        action('a_one', 'write', 'ask'),
        action('b_one', 'write', 'always'),
      ]),
    );
    for (const permission of ['always', 'ask', 'off'])
      expect(choice('write', permission).getAttribute('data-state')).toBe(
        'off',
      );
    expect(choice('write', 'customize').getAttribute('data-state')).toBe('on');
    expect(rowSelect('A one')?.textContent).toBe(
      'settings.connectors.permission.ask',
    );
    expect(rowSelect('B one')?.textContent).toBe(
      'settings.connectors.permission.always',
    );
  });

  it('folds the actions until Customize, whatever the length', async () => {
    await render(tool([action('get_issue', 'read', 'always')]));
    expect(container.textContent).not.toContain('Get issue');
    expect(choice('read', 'always').getAttribute('data-state')).toBe('on');
    await customize('read');
    expect(choice('read', 'customize').getAttribute('data-state')).toBe('on');
    expect(choice('read', 'always').getAttribute('data-state')).toBe('off');
    expect(container.textContent).toContain('Get issue');
    expect(container.textContent).toContain('Does get_issue.');
    // No separate fold link: the group choice folds them again.
    expect(
      Array.from(container.querySelectorAll('button')).some((b) =>
        b.textContent?.includes('settings.connectors.permission.fold'),
      ),
    ).toBe(false);
    await act(async () => choice('read', 'always').click());
    expect(container.textContent).not.toContain('Get issue');
    // It already was: nothing to save.
    expect(connectors.setToolPermissions).not.toHaveBeenCalled();
  });

  it('keeps the actions open after one row changes', async () => {
    await render(
      tool([
        action('a_one', 'write', 'ask'),
        action('b_one', 'write', 'always'),
      ]),
    );
    const trigger = rowSelect('B one')!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
    });
    const ask = Array.from(
      document.body.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((o) => o.textContent === 'settings.connectors.permission.ask')!;
    await act(async () => ask.click());
    expect(connectors.setToolPermissions).toHaveBeenCalledWith(
      'conn-1',
      'tool-1',
      { b_one: 'ask' },
      null,
    );
    // Both agree now, but the rows the user is editing stay.
    expect(choice('write', 'customize').getAttribute('data-state')).toBe('on');
    expect(container.textContent).toContain('B one');
  });

  it('renders what it is given inside its card, above the groups', async () => {
    await render(
      tool([action('create_issue', 'write', 'ask')]),
      <p data-testid="extra">Extra row</p>,
    );
    const extra = container.querySelector('[data-testid="extra"]')!;
    const card = container.querySelector('[data-slot="card"]')!;
    expect(card.contains(extra)).toBe(true);
    expect(
      extra.compareDocumentPosition(group('write')) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it('follows the tool when its actions change', async () => {
    await render(tool([action('old_one', 'read', 'always')]));
    await customize('read');
    await render(tool([action('new_one', 'read', 'always')]));
    expect(container.textContent).toContain('New one');
    expect(container.textContent).not.toContain('Old one');
  });

  const button = (text: string) =>
    Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === text,
    )!;
  const typeInto = (input: HTMLInputElement, value: string) => {
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  };

  it('marks an action that has fixed values', async () => {
    await render(
      tool([
        action('telegram_send_message', 'write', 'ask', [
          param('text', false),
          param('chat_id', true, '-100'),
        ]),
      ]),
    );
    await customize('write');
    expect(container.textContent).toContain(
      'settings.connectors.parameters.fixedCount:1',
    );
  });

  it('fixes a parameter to a value the AI cannot change', async () => {
    const send = action('telegram_send_message', 'write', 'ask', [
      param('text', false),
      param('chat_id', false),
    ]);
    connectors.setToolParameters.mockResolvedValue({
      success: true,
      tool: tool([
        {
          ...send,
          parameters: [param('text', false), param('chat_id', true, '-100')],
        },
      ]),
    });
    await render(tool([send]));
    await customize('write');
    await act(async () =>
      button('settings.connectors.parameters.show').click(),
    );
    const row = container.querySelector<HTMLElement>(
      '[data-parameter="chat_id"]',
    )!;
    await act(async () =>
      row.querySelector<HTMLButtonElement>('[data-mode="fixed"]')!.click(),
    );
    const input = row.querySelector<HTMLInputElement>('input')!;
    await act(async () => typeInto(input, '-100'));
    expect(connectors.setToolParameters).not.toHaveBeenCalled();
    await act(async () =>
      button('settings.connectors.parameters.save').click(),
    );
    expect(connectors.setToolParameters).toHaveBeenCalledWith(
      'conn-1',
      'tool-1',
      'telegram_send_message',
      { chat_id: '-100' },
      null,
    );
    expect(container.textContent).toContain(
      'settings.connectors.parameters.fixedCount:1',
    );
  });

  it('lets the AI decide a fixed parameter again', async () => {
    connectors.setToolParameters.mockResolvedValue({
      success: true,
      tool: tool([]),
    });
    await render(
      tool([
        action('telegram_send_message', 'write', 'ask', [
          param('chat_id', true, '-100'),
        ]),
      ]),
    );
    await customize('write');
    await act(async () =>
      button('settings.connectors.parameters.show').click(),
    );
    const row = container.querySelector<HTMLElement>(
      '[data-parameter="chat_id"]',
    )!;
    expect(row.querySelector<HTMLInputElement>('input')!.value).toBe('-100');
    await act(async () =>
      row.querySelector<HTMLButtonElement>('[data-mode="ai"]')!.click(),
    );
    expect(connectors.setToolParameters).toHaveBeenCalledWith(
      'conn-1',
      'tool-1',
      'telegram_send_message',
      { chat_id: null },
      null,
    );
  });

  it('shows a chat the account sets as set there, not as a choice', async () => {
    await render(
      tool([
        action('telegram_send_message', 'write', 'ask', [
          { ...param('chat_id', true, '-100'), set_by: 'account' },
        ]),
      ]),
    );
    await customize('write');
    await act(async () =>
      button('settings.connectors.parameters.show').click(),
    );
    const row = container.querySelector<HTMLElement>(
      '[data-parameter="chat_id"]',
    )!;
    expect(row.textContent).toContain(
      'settings.connectors.parameters.fromAccount',
    );
    expect(row.querySelector('[data-mode]')).toBeNull();
  });

  it('leaves the explanation to the drawer: no footnote in the card', async () => {
    await render(tool([action('create_issue', 'write', 'ask')]));
    expect(container.textContent).not.toContain(
      'settings.connectors.permission.hint',
    );
  });

  describe('prompt-injection warnings', () => {
    const scored = (name: string, p: number | null) => ({
      ...action(name, 'write', 'ask'),
      injection: p === null ? null : { p, scorer: 'arc-decide:v0.2' },
    });

    it('warns once above the groups and marks each flagged action', async () => {
      await render(
        tool([
          scored('create_issue', 0.83),
          scored('delete_issue', 0.12),
          scored('archive_issue', null),
          { ...scored('get_issue', 0.5), access: 'read' as const },
        ]),
      );
      const warning = container.querySelector<HTMLElement>(
        '[data-testid="tool-injection-warning"]',
      )!;
      expect(warning.dataset.slot).toBe('alert');
      expect(warning.className).toContain('text-warning');
      expect(warning.textContent).toBe(
        'settings.connectors.injection.notice:2',
      );
      await customize('write');
      const flagged = Array.from(container.querySelectorAll('li'))
        .filter((li) =>
          li.textContent?.includes('settings.connectors.injection.flagged'),
        )
        .map((li) => li.querySelector('p')?.title);
      expect(flagged).toEqual(['create_issue']);
      // Warn only: the flagged action keeps its permission.
      expect(connectors.setToolPermissions).not.toHaveBeenCalled();
    });

    it('says nothing when no description was flagged', async () => {
      await render(tool([scored('create_issue', 0.2), scored('b', null)]));
      expect(
        container.querySelector('[data-testid="tool-injection-warning"]'),
      ).toBeNull();
    });
  });
  it("says only a team's Admins change its account's tools when the server refuses", async () => {
    connectors.setToolPermissions.mockResolvedValue({
      success: false,
      error: 'connection_admin_required',
    });
    await render(tool([action('get_issue', 'read', 'always')]));
    await act(async () => choice('read', 'ask').click());
    expect(toastMessage()).toBe(
      'settings.connectors.team.errors.adminRequired',
    );
    // The choice goes back.
    expect(choice('read', 'always').getAttribute('data-state')).toBe('on');
  });

  it('keeps the generic line for any other failure', async () => {
    connectors.setToolPermissions.mockResolvedValue({
      success: false,
      error: 'Tool not found',
    });
    await render(tool([action('get_issue', 'read', 'always')]));
    await act(async () => choice('read', 'ask').click());
    expect(toastMessage()).toBe('settings.connectors.permission.saveFailed');
  });
});
