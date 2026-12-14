import { act, useCallback, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, useLocation } from 'react-router-dom';

// A JWT whose payload is {"sub":"me"}.
const TOKEN = `x.${btoa(JSON.stringify({ sub: 'me' }))}.y`;

const mockState = {
  preference: { token: TOKEN },
  workspace: {
    current: 'personal',
    workspaces: [{ id: 'personal', kind: 'personal', name: 'Personal' }],
    loaded: true,
    loading: false,
    epoch: 0,
    lastReason: null,
    latestRequestId: null,
  },
};

// What a dispatched thunk's unwrap() does (deleteTeam here).
const mockUnwrap = vi.fn(() => Promise.resolve());
const mockDispatch = vi.fn((action: unknown) => {
  void action;
  return { unwrap: () => mockUnwrap() };
});

vi.mock('react-redux', () => ({
  useSelector: (selector: (s: unknown) => unknown) => selector(mockState),
  useDispatch: () => mockDispatch,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (!opts) return key;
      const params = Object.entries(opts)
        .filter(([k]) => k !== 'defaultValue' && k !== 'interpolation')
        .map(([k, v]) => `${k}=${v}`)
        .join(',');
      return params ? `${key}(${params})` : key;
    },
  }),
}));

vi.mock('../../modals/ConfirmationModal', async () => {
  const { useState } = await import('react');
  return {
    default: function MockConfirm(props: {
      modalState: string;
      setModalState: (s: string) => void;
      message: string;
      submitLabel: string;
      error?: string | ((reason: unknown) => string);
      handleSubmit: () => unknown;
    }) {
      const [failed, setFailed] = useState<{ reason: unknown } | null>(null);
      if (props.modalState !== 'ACTIVE') return null;
      const submit = () => {
        const result = props.handleSubmit();
        if (result instanceof Promise) {
          result.then(
            () => props.setModalState('INACTIVE'),
            (reason: unknown) => setFailed({ reason }),
          );
        } else props.setModalState('INACTIVE');
      };
      return (
        <div role="dialog" data-testid="confirm">
          <h2>{props.message}</h2>
          {failed && (
            <p data-testid="confirm-error">
              {typeof props.error === 'function'
                ? props.error(failed.reason)
                : props.error}
            </p>
          )}
          <button type="button" onClick={submit}>
            {props.submitLabel}
          </button>
        </div>
      );
    },
  };
});

const update = vi.fn();
const listMembers = vi.fn();
const transferOwner = vi.fn();
vi.mock('../../api/services/teamsService', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/services/teamsService')>()),
  default: {
    update: (...a: unknown[]) => update(...a),
    listMembers: (...a: unknown[]) => listMembers(...a),
    transferOwner: (...a: unknown[]) => transferOwner(...a),
  },
}));

import type { Team } from '../teamsSlice';
import SettingsForm from './SettingsTab';
import TeamHeaderActions from './TeamHeaderActions';

// Render the page's Settings pair, including the same queued save in both exits.
function SettingsTab({
  onLeaveSave,
  ...props
}: Parameters<typeof SettingsForm>[0]) {
  const [save, setSave] = useState<(() => Promise<void>) | null>(null);
  const expose = useCallback(
    (next: (() => Promise<void>) | null) => {
      onLeaveSave?.(next);
      setSave(() => next);
    },
    [onLeaveSave],
  );
  return (
    <>
      <TeamHeaderActions team={props.team} role={props.role} save={save} />
      <SettingsForm {...props} onLeaveSave={expose} />
    </>
  );
}

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const flush = async () => {
  for (let i = 0; i < 8; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
};

const body = () => document.body;

const TEAM: Team = {
  id: 't1',
  name: 'Operations',
  slug: 'operations',
  owner_id: 'me',
  is_owner: true,
  description: 'Freight desk',
};

function Where() {
  return <div data-testid="where">{useLocation().pathname}</div>;
}

describe('SettingsTab', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    update.mockReset().mockResolvedValue({ success: true });
    transferOwner.mockReset().mockResolvedValue({ success: true });
    listMembers.mockReset().mockResolvedValue({
      members: [
        {
          user_id: 'me',
          email: 'me@x.io',
          role: 'team_admin',
          team_role: 'owner',
        },
        {
          user_id: 'dana',
          email: 'dana@x.io',
          role: 'team_member',
          team_role: 'editor',
        },
      ],
      total: 2,
    });
    mockDispatch.mockClear();
    mockUnwrap.mockReset().mockImplementation(() => Promise.resolve());
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    vi.useRealTimers();
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = async (
    team: Team = TEAM,
    role: 'owner' | 'admin' = 'owner',
  ) => {
    act(() => {
      root.render(
        <MemoryRouter initialEntries={['/teams/t1/settings']}>
          <SettingsTab team={team} role={role} />
          <Where />
        </MemoryRouter>,
      );
    });
    await flush();
  };

  const button = (label: string, scope: ParentNode = body()) =>
    Array.from(
      scope.querySelectorAll<HTMLButtonElement>('button,[role="menuitem"]'),
    ).find((b) => b.textContent === label);

  const nameField = () =>
    body().querySelector<HTMLInputElement>('input[name="team-name"]')!;

  const typeInto = (
    field: HTMLInputElement | HTMLTextAreaElement,
    value: string,
  ) =>
    act(() => {
      Object.getOwnPropertyDescriptor(
        Object.getPrototypeOf(field),
        'value',
      )!.set!.call(field, value);
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });

  const actions = () =>
    mockDispatch.mock.calls.map(([action]) => action as { type?: string });

  const openActions = async () => {
    const trigger = body().querySelector<HTMLButtonElement>(
      '[aria-haspopup="menu"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    await flush();
  };

  const deleteAndConfirm = async () => {
    await openActions();
    act(() => button('settings.teams.deleteTeam')!.click());
    await flush();
    const confirm = body().querySelector('[data-testid="confirm"]')!;
    act(() => button('settings.teams.delete', confirm)!.click());
    await flush();
  };

  it("names what the team still owns when it can't be deleted, and opens it", async () => {
    mockUnwrap.mockImplementation(() =>
      Promise.reject({
        name: 'TeamsApiError',
        message: 'Move or delete the team items first',
        code: 'team_not_empty',
        counts: { agent: 3, source: 2, folder: 1, schedules: 4 },
      }),
    );
    await render();
    await deleteAndConfirm();
    // The confirm closes; the page says why, with the counts.
    expect(body().querySelector('[data-testid="confirm"]')).toBeNull();
    const alert = body().querySelector('[data-slot="alert"]')!;
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.title(name=Operations)',
    );
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.counts.agent(count=3)',
    );
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.counts.source(count=2)',
    );
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.counts.folder(count=1)',
    );
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.counts.other(count=4)',
    );
    const open = button(
      'settings.teams.notEmpty.open(name=Operations)',
      alert,
    )!;
    act(() => open.click());
    await flush();
    expect(actions()).toContainEqual(
      expect.objectContaining({
        type: 'workspace/switched',
        payload: { id: 't1', reason: 'user' },
      }),
    );
    expect(body().querySelector('[data-testid="where"]')?.textContent).toBe(
      '/agents/manage',
    );
  });

  it("names the team's connections, which only a removal on Connectors ends", async () => {
    mockUnwrap.mockImplementation(() =>
      Promise.reject({
        name: 'TeamsApiError',
        message: 'Move or delete the team items first',
        code: 'team_not_empty',
        counts: { connection: 2 },
      }),
    );
    await render();
    await deleteAndConfirm();
    const alert = body().querySelector('[data-slot="alert"]')!;
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.counts.connection(count=2)',
    );
    expect(alert.textContent).not.toContain(
      'settings.teams.notEmpty.counts.other',
    );
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.connectionsHint',
    );
    // Connections never move: no "Move them to Personal" for them alone.
    expect(alert.textContent).not.toContain('settings.teams.notEmpty.hint');
    act(() => button('settings.teams.notEmpty.openConnectors', alert)!.click());
    await flush();
    expect(actions()).toContainEqual(
      expect.objectContaining({
        type: 'workspace/switched',
        payload: { id: 't1', reason: 'user' },
      }),
    );
    expect(body().querySelector('[data-testid="where"]')?.textContent).toBe(
      '/settings/connectors',
    );
  });

  it("names the team's custom models, which only a removal on Custom models ends", async () => {
    mockUnwrap.mockImplementation(() =>
      Promise.reject({
        name: 'TeamsApiError',
        message: 'Remove its connections and/or custom models',
        code: 'team_not_empty',
        counts: { custom_model: 2 },
      }),
    );
    await render();
    await deleteAndConfirm();
    const alert = body().querySelector('[data-slot="alert"]')!;
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.counts.custom_model(count=2)',
    );
    expect(alert.textContent).not.toContain(
      'settings.teams.notEmpty.counts.other',
    );
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.customModelsHint',
    );
    // Models never move: no "Move them to Personal" for them alone.
    expect(alert.textContent).not.toContain('settings.teams.notEmpty.hint');
    expect(alert.textContent).not.toContain(
      'settings.teams.notEmpty.connectionsHint',
    );
    act(() =>
      button('settings.teams.notEmpty.openCustomModels', alert)!.click(),
    );
    await flush();
    expect(actions()).toContainEqual(
      expect.objectContaining({
        type: 'workspace/switched',
        payload: { id: 't1', reason: 'user' },
      }),
    );
    expect(body().querySelector('[data-testid="where"]')?.textContent).toBe(
      '/settings/custom-models',
    );
  });

  it('says both what to move and what to remove when it holds both', async () => {
    mockUnwrap.mockImplementation(() =>
      Promise.reject({
        name: 'TeamsApiError',
        message: 'Move or delete the team items first',
        code: 'team_not_empty',
        counts: { agent: 1, connection: 1 },
      }),
    );
    await render();
    await deleteAndConfirm();
    const alert = body().querySelector('[data-slot="alert"]')!;
    expect(alert.textContent).toContain('settings.teams.notEmpty.hint');
    expect(alert.textContent).toContain(
      'settings.teams.notEmpty.connectionsHint',
    );
    expect(
      button('settings.teams.notEmpty.open(name=Operations)', alert),
    ).toBeDefined();
    expect(
      button('settings.teams.notEmpty.openConnectors', alert),
    ).toBeDefined();
  });

  it('keeps any other refusal in the dialog', async () => {
    mockUnwrap.mockImplementation(() =>
      Promise.reject({ name: 'TeamsApiError', message: 'Only the owner' }),
    );
    await render();
    await deleteAndConfirm();
    expect(
      body().querySelector('[data-testid="confirm-error"]')?.textContent,
    ).toBe('Only the owner');
  });

  it('goes back to the teams list once the team is deleted', async () => {
    await render();
    await deleteAndConfirm();
    expect(body().querySelector('[data-testid="where"]')?.textContent).toBe(
      '/teams',
    );
  });

  it('saves the name and description', async () => {
    await render();
    const name = body().querySelector<HTMLInputElement>(
      'input[name="team-name"]',
    )!;
    expect(name.value).toBe('Operations');
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    act(() => {
      setter.call(name, 'Ops desk');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    act(() => button('settings.teams.save')!.click());
    await flush();
    expect(update).toHaveBeenCalledWith(
      't1',
      { name: 'Ops desk', description: 'Freight desk' },
      TOKEN,
    );
  });

  it('tells the page when the form has unsaved changes', async () => {
    const onDirtyChange = vi.fn();
    const page = (team: Team) => (
      <MemoryRouter initialEntries={['/teams/t1/settings']}>
        <SettingsTab team={team} role="owner" onDirtyChange={onDirtyChange} />
      </MemoryRouter>
    );
    act(() => root.render(page(TEAM)));
    await flush();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    const name = body().querySelector<HTMLInputElement>(
      'input[name="team-name"]',
    )!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    act(() => {
      setter.call(name, 'Ops desk');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);

    act(() => button('settings.teams.save')!.click());
    await flush();
    // The save reloads the teams list; the team comes back renamed.
    act(() => root.render(page({ ...TEAM, name: 'Ops desk' })));
    await flush();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  // The page's leave dialog saves through the tab: offered only while the
  // edit can be saved, and a refused save rejects with what to show.
  it("gives the page a save for its leave dialog while the name isn't blank", async () => {
    const onLeaveSave = vi.fn();
    act(() =>
      root.render(
        <MemoryRouter initialEntries={['/teams/t1/settings']}>
          <SettingsTab team={TEAM} role="owner" onLeaveSave={onLeaveSave} />
        </MemoryRouter>,
      ),
    );
    await flush();
    expect(onLeaveSave).toHaveBeenLastCalledWith(null);
    const name = body().querySelector<HTMLInputElement>(
      'input[name="team-name"]',
    )!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    const type = (value: string) =>
      act(() => {
        setter.call(name, value);
        name.dispatchEvent(new Event('input', { bubbles: true }));
      });
    type('Ops desk');
    const save = onLeaveSave.mock.lastCall![0] as () => Promise<void>;
    expect(save).toBeTypeOf('function');
    await act(async () => save());
    expect(update).toHaveBeenCalledWith(
      't1',
      { name: 'Ops desk', description: 'Freight desk' },
      TOKEN,
    );

    update.mockResolvedValue({ success: false, message: 'Name taken' });
    await expect(
      (onLeaveSave.mock.lastCall![0] as () => Promise<void>)(),
    ).rejects.toThrow('Name taken');

    type('  ');
    expect(onLeaveSave).toHaveBeenLastCalledWith(null);
    act(() => root.render(<MemoryRouter />));
    expect(onLeaveSave).toHaveBeenLastCalledWith(null);
  });

  // The inline Save is running: the leave dialog's save waits for it, then
  // saves what the form holds, so the older edit can't land last.
  it('runs the leave save after a running save, with the newer edit', async () => {
    const onLeaveSave = vi.fn();
    let finishFirst!: (value: { success: boolean }) => void;
    update
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishFirst = resolve;
        }),
      )
      .mockResolvedValue({ success: true });
    act(() =>
      root.render(
        <MemoryRouter initialEntries={['/teams/t1/settings']}>
          <SettingsTab team={TEAM} role="owner" onLeaveSave={onLeaveSave} />
        </MemoryRouter>,
      ),
    );
    await flush();
    const name = body().querySelector<HTMLInputElement>(
      'input[name="team-name"]',
    )!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    const type = (value: string) =>
      act(() => {
        setter.call(name, value);
        name.dispatchEvent(new Event('input', { bubbles: true }));
      });
    type('First');
    act(() => button('settings.teams.save')!.click());
    await flush();
    type('Second');
    const leaveSave = onLeaveSave.mock.lastCall![0] as () => Promise<void>;
    let saved!: Promise<void>;
    await act(async () => {
      saved = leaveSave();
    });
    await flush();
    expect(update).toHaveBeenCalledTimes(1);

    await act(async () => finishFirst({ success: true }));
    await act(async () => saved);
    expect(update).toHaveBeenCalledTimes(2);
    expect(update).toHaveBeenLastCalledWith(
      't1',
      { name: 'Second', description: 'Freight desk' },
      TOKEN,
    );
  });

  it('runs the leave save even when the running save fails', async () => {
    const onLeaveSave = vi.fn();
    let failFirst!: (reason: unknown) => void;
    update
      .mockReturnValueOnce(
        new Promise((_, reject) => {
          failFirst = reject;
        }),
      )
      .mockResolvedValue({ success: true });
    act(() =>
      root.render(
        <MemoryRouter initialEntries={['/teams/t1/settings']}>
          <SettingsTab team={TEAM} role="owner" onLeaveSave={onLeaveSave} />
        </MemoryRouter>,
      ),
    );
    await flush();
    const name = body().querySelector<HTMLInputElement>(
      'input[name="team-name"]',
    )!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    const type = (value: string) =>
      act(() => {
        setter.call(name, value);
        name.dispatchEvent(new Event('input', { bubbles: true }));
      });
    type('First');
    act(() => button('settings.teams.save')!.click());
    await flush();
    type('Second');
    const leaveSave = onLeaveSave.mock.lastCall![0] as () => Promise<void>;
    let saved!: Promise<void>;
    await act(async () => {
      saved = leaveSave();
    });
    await act(async () => failFirst(new Error('down')));
    await act(async () => expect(saved).resolves.toBeUndefined());
    expect(update).toHaveBeenCalledTimes(2);
    expect(update).toHaveBeenLastCalledWith(
      't1',
      { name: 'Second', description: 'Freight desk' },
      TOKEN,
    );
  });

  // A save reloads the teams list; the reader may type on before it lands.
  // The refresh takes over only fields nobody has edited since.
  const settingsPage = (
    team: Team,
    props: Partial<Parameters<typeof SettingsTab>[0]> = {},
  ) => (
    <MemoryRouter initialEntries={['/teams/t1/settings']}>
      <SettingsTab team={team} role="owner" {...props} />
    </MemoryRouter>
  );

  it('keeps what was typed after a save when its refresh lands', async () => {
    const onDirtyChange = vi.fn();
    const onLeaveSave = vi.fn();
    const page = (team: Team) =>
      settingsPage(team, { onDirtyChange, onLeaveSave });
    act(() => root.render(page(TEAM)));
    await flush();
    const name = nameField();
    typeInto(name, 'First');
    act(() => button('settings.teams.save')!.click());
    await flush();
    expect(update).toHaveBeenCalledTimes(1);
    typeInto(name, 'Second');

    act(() => root.render(page({ ...TEAM, name: 'First' })));
    await flush();
    expect(name.value).toBe('Second');
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    expect(button('settings.teams.save')!.disabled).toBe(false);
    expect(onLeaveSave.mock.lastCall![0]).toBeTypeOf('function');
  });

  it('keeps the newer edit when its leave save is refused after an earlier refresh', async () => {
    const onLeaveSave = vi.fn();
    let finishFirst!: (value: { success: boolean }) => void;
    let finishSecond!: (value: { success: boolean; message?: string }) => void;
    update
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishFirst = resolve;
        }),
      )
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishSecond = resolve;
        }),
      );
    const page = (team: Team) => settingsPage(team, { onLeaveSave });
    act(() => root.render(page(TEAM)));
    await flush();
    const name = nameField();
    typeInto(name, 'First');
    act(() => button('settings.teams.save')!.click());
    await flush();
    typeInto(name, 'Second');
    const leaveSave = onLeaveSave.mock.lastCall![0] as () => Promise<void>;
    let saved!: Promise<void>;
    await act(async () => {
      saved = leaveSave();
    });
    await act(async () => finishFirst({ success: true }));
    await flush();
    expect(update).toHaveBeenCalledTimes(2);
    expect(update).toHaveBeenLastCalledWith(
      't1',
      { name: 'Second', description: 'Freight desk' },
      TOKEN,
    );

    // The first save's refresh lands, then the second save is refused.
    act(() => root.render(page({ ...TEAM, name: 'First' })));
    await flush();
    expect(name.value).toBe('Second');
    const refused = expect(saved).rejects.toThrow('Name taken');
    await act(async () =>
      finishSecond({ success: false, message: 'Name taken' }),
    );
    await act(async () => refused);
    await flush();
    expect(name.value).toBe('Second');
    expect(button('settings.teams.save')!.disabled).toBe(false);
    expect(onLeaveSave.mock.lastCall![0]).toBeTypeOf('function');
  });

  it('takes a change made elsewhere into a field left alone', async () => {
    act(() => root.render(settingsPage(TEAM)));
    await flush();
    const name = nameField();
    const description = body().querySelector('textarea')!;
    typeInto(description, 'Quotes desk');

    act(() =>
      root.render(
        settingsPage({ ...TEAM, name: 'Ops desk', description: 'Billing' }),
      ),
    );
    await flush();
    expect(name.value).toBe('Ops desk');
    expect(description.value).toBe('Quotes desk');
  });

  it('takes a rename made elsewhere before its refresh into a field saved and left alone', async () => {
    const onDirtyChange = vi.fn();
    const page = (team: Team) => settingsPage(team, { onDirtyChange });
    act(() => root.render(page(TEAM)));
    await flush();
    const name = nameField();
    typeInto(name, 'First');
    act(() => button('settings.teams.save')!.click());
    await flush();

    // Another admin renames the team before the save's refresh reads it.
    act(() => root.render(page({ ...TEAM, name: 'Ops desk' })));
    await flush();
    expect(name.value).toBe('Ops desk');
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    // A later save sends the rename back, not the name saved before it.
    typeInto(body().querySelector('textarea')!, 'Billing');
    act(() => button('settings.teams.save')!.click());
    await flush();
    expect(update).toHaveBeenLastCalledWith(
      't1',
      { name: 'Ops desk', description: 'Billing' },
      TOKEN,
    );
  });

  it('keeps an edit back to the old name made after a save when its refresh lands', async () => {
    act(() => root.render(settingsPage(TEAM)));
    await flush();
    const name = nameField();
    typeInto(name, 'First');
    act(() => button('settings.teams.save')!.click());
    await flush();
    typeInto(name, 'Operations');

    act(() => root.render(settingsPage({ ...TEAM, name: 'First' })));
    await flush();
    expect(name.value).toBe('Operations');
  });

  // The server stores what an API client sends, padding included.
  it('opens clean on a padded name and description', async () => {
    const onDirtyChange = vi.fn();
    act(() =>
      root.render(
        settingsPage(
          { ...TEAM, name: '  Operations  ', description: 'Freight desk\n' },
          { onDirtyChange },
        ),
      ),
    );
    await flush();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    expect(button('settings.teams.save')!.disabled).toBe(true);
  });

  it('takes a change made elsewhere into a field left alone on a padded value', async () => {
    const padded = {
      ...TEAM,
      name: '  Operations  ',
      description: 'Freight desk\n',
    };
    act(() => root.render(settingsPage(padded)));
    await flush();
    const name = nameField();
    const description = body().querySelector('textarea')!;

    act(() =>
      root.render(
        settingsPage({ ...padded, name: 'Sales', description: 'Billing' }),
      ),
    );
    await flush();
    expect(name.value).toBe('Sales');
    expect(description.value).toBe('Billing');
  });

  it('is clean after a save the refresh brings back trimmed', async () => {
    const onDirtyChange = vi.fn();
    const page = (team: Team) => settingsPage(team, { onDirtyChange });
    act(() => root.render(page(TEAM)));
    await flush();
    const name = nameField();
    typeInto(name, '  Ops desk  ');
    act(() => button('settings.teams.save')!.click());
    await flush();
    expect(update).toHaveBeenCalledWith(
      't1',
      { name: 'Ops desk', description: 'Freight desk' },
      TOKEN,
    );

    act(() => root.render(page({ ...TEAM, name: 'Ops desk' })));
    await flush();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    expect(button('settings.teams.save')!.disabled).toBe(true);
  });

  it('shows another team as it is, dropping unsaved edits', async () => {
    const onDirtyChange = vi.fn();
    const page = (team: Team) => settingsPage(team, { onDirtyChange });
    act(() => root.render(page(TEAM)));
    await flush();
    const name = nameField();
    const description = body().querySelector('textarea')!;
    typeInto(name, 'Ops desk');
    typeInto(description, 'Quotes desk');
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);

    act(() =>
      root.render(
        page({ ...TEAM, id: 't2', name: 'Sales', description: 'Quotes' }),
      ),
    );
    await flush();
    expect(name.value).toBe('Sales');
    expect(description.value).toBe('Quotes');
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it('reports nothing unsaved once it closes', async () => {
    const onDirtyChange = vi.fn();
    act(() =>
      root.render(
        <MemoryRouter initialEntries={['/teams/t1/settings']}>
          <SettingsTab team={TEAM} role="owner" onDirtyChange={onDirtyChange} />
        </MemoryRouter>,
      ),
    );
    await flush();
    const name = body().querySelector<HTMLInputElement>(
      'input[name="team-name"]',
    )!;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!;
    act(() => {
      setter.call(name, 'Ops desk');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    act(() => root.render(<MemoryRouter />));
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  const openPicker = async () => {
    expect(listMembers).not.toHaveBeenCalled();
    await openActions();
    expect(button('settings.teams.leave.action')).toBeUndefined();
    await act(async () => button('settings.teams.transfer.title')!.click());
    await flush();
    expect(body().querySelector('[role="dialog"]')).not.toBeNull();
    const trigger = body().querySelector<HTMLElement>(
      '[role="combobox"][aria-label="settings.teams.transfer.memberLabel"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
      trigger.click();
    });
    await flush();
  };
  const pickerOptions = () =>
    Array.from(body().querySelectorAll<HTMLElement>('[role="option"]'));

  it('lets the owner hand the team to another member', async () => {
    await render();
    await openPicker();
    const options = pickerOptions();
    // Not yourself.
    expect(options.map((o) => o.textContent)).toEqual(['dana@x.io']);
    await act(async () => options[0].click());
    act(() => button('settings.teams.transfer.action')!.click());
    await flush();
    const confirm = body().querySelector('[data-testid="confirm"]')!;
    expect(confirm.textContent).toContain(
      'settings.teams.transfer.confirm(name=dana@x.io,team=Operations)',
    );
    act(() => button('settings.teams.transfer.submit', confirm)!.click());
    await flush();
    expect(transferOwner).toHaveBeenCalledWith('t1', 'dana', TOKEN);
  });

  it('reopens Transfer immediately without reissuing the previous search', async () => {
    await render();
    await openPicker();
    vi.useFakeTimers();
    typeInto(
      body().querySelector<HTMLInputElement>('[data-slot="command-input"]')!,
      'zed',
    );
    await act(async () => vi.advanceTimersByTimeAsync(250));
    expect(listMembers.mock.lastCall![2].q).toBe('zed');
    // Dismiss the combobox, then the transfer dialog.
    for (let i = 0; i < 2; i++) {
      await act(async () => {
        document.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
        await vi.advanceTimersByTimeAsync(0);
      });
    }
    expect(body().querySelector('[role="dialog"]')).toBeNull();
    listMembers.mockClear();
    await openPicker();
    expect(listMembers.mock.calls.map((call) => call[2].q)).toEqual([
      undefined,
    ]);
    expect(pickerOptions().map((o) => o.textContent)).toEqual(['dana@x.io']);
  });

  // A team can be larger than one page of members: the server searches.
  it('finds any member by name, past the first page', async () => {
    listMembers.mockImplementation(
      (_id: string, _token: string, opts?: { q?: string }) =>
        Promise.resolve(
          opts?.q === 'zed'
            ? {
                members: [
                  {
                    user_id: 'zed',
                    email: 'zed@x.io',
                    role: 'team_member',
                    team_role: 'viewer',
                  },
                ],
                total: 1,
              }
            : {
                members: [
                  {
                    user_id: 'dana',
                    email: 'dana@x.io',
                    role: 'team_member',
                    team_role: 'editor',
                  },
                ],
                total: 240,
              },
        ),
    );
    await render();
    await openPicker();
    const input = body().querySelector<HTMLInputElement>(
      '[data-slot="command-input"]',
    )!;
    vi.useFakeTimers();
    typeInto(input, 'zed');
    await act(async () => vi.advanceTimersByTimeAsync(250));
    expect(listMembers).toHaveBeenCalledWith(
      't1',
      TOKEN,
      expect.objectContaining({ q: 'zed' }),
    );
    const options = pickerOptions();
    expect(options.map((o) => o.textContent)).toEqual(['zed@x.io']);
    await act(async () => options[0].click());
    act(() => button('settings.teams.transfer.action')!.click());
    await flush();
    const confirm = body().querySelector('[data-testid="confirm"]')!;
    act(() => button('settings.teams.transfer.submit', confirm)!.click());
    await flush();
    expect(transferOwner).toHaveBeenCalledWith('t1', 'zed', TOKEN);
  });

  it('gives an Admin who is not the owner no transfer or delete', async () => {
    await render({ ...TEAM, is_owner: false, owner_id: 'lena' }, 'admin');
    expect(button('settings.teams.save')).toBeDefined();
    await openActions();
    expect(button('settings.teams.deleteTeam')).toBeUndefined();
    expect(button('settings.teams.transfer.title')).toBeUndefined();
    expect(listMembers).not.toHaveBeenCalled();
  });
});
