import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  type NavigateFunction,
} from 'react-router-dom';

const mockState = {
  preference: { token: 'tok' },
  teams: {
    teams: [] as Array<Record<string, unknown>>,
    loading: false,
    error: null as string | null,
  },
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

const mockDispatch = vi.fn((action: unknown) => {
  void action;
  return { unwrap: () => Promise.resolve() };
});

vi.mock('react-redux', () => ({
  useSelector: (selector: (s: unknown) => unknown) => selector(mockState),
  useDispatch: () => mockDispatch,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts?.name ? `${key}(${opts.name})` : key,
  }),
}));

vi.mock('../../navigation/SectionShell', () => ({
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('../../navigation/DetailBreadcrumb', () => ({
  default: ({ onParentClick }: { onParentClick: () => void }) => (
    <button type="button" data-testid="crumb" onClick={onParentClick} />
  ),
}));

// Each tab is a marker naming the role it was given.
vi.mock('./MembersTab', () => ({
  default: ({
    role,
    onOwnRoleChanged,
  }: {
    role: string;
    onOwnRoleChanged?: () => void;
  }) => (
    <div data-testid="tab-members" data-role={role}>
      <button type="button" data-testid="own-role" onClick={onOwnRoleChanged} />
    </div>
  ),
}));
vi.mock('./SharedItemsTab', () => ({
  default: ({ role }: { role: string }) => (
    <div data-testid="tab-shared" data-role={role} />
  ),
}));
vi.mock('./SettingsTab', async () => {
  const { useEffect } = await import('react');
  return {
    default: function MockSettingsTab({
      role,
      onDirtyChange,
      onLeaveSave,
    }: {
      role: string;
      onDirtyChange?: (dirty: boolean) => void;
      onLeaveSave?: (save: (() => Promise<void>) | null) => void;
    }) {
      useEffect(
        () => () => {
          onDirtyChange?.(false);
          onLeaveSave?.(null);
        },
        [],
      );
      return (
        <div data-testid="tab-settings" data-role={role}>
          <button
            type="button"
            data-testid="settings-edit"
            onClick={() => onDirtyChange?.(true)}
          />
          {/* An edit with a name: the tab hands the page its save. */}
          <button
            type="button"
            data-testid="settings-edit-savable"
            onClick={() => {
              onDirtyChange?.(true);
              onLeaveSave?.(saveSettings);
            }}
          />
        </div>
      );
    },
  };
});
vi.mock('./UsageTab', () => ({
  default: ({ role }: { role: string }) => (
    <div data-testid="tab-usage" data-role={role} />
  ),
}));

const saveSettings = vi.fn(() => Promise.resolve());
const listGrants = vi.fn();
vi.mock('../../api/services/teamsService', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/services/teamsService')>()),
  default: {
    listGrants: (...a: unknown[]) => listGrants(...a),
    list: () => Promise.resolve({ teams: [] }),
  },
}));

import Teams from '../../settings/Teams';
import { ownsTeam, TEAM_TABS, teamPath, visibleTeamTabs } from './teamTabs';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const flush = async () => {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
};

const body = () => document.body;

let navigateTo: NavigateFunction | null = null;

function Where() {
  navigateTo = useNavigate();
  return <div data-testid="where">{useLocation().pathname}</div>;
}

describe('the team tabs config', () => {
  it('has a Usage tab for the owner and admins', () => {
    const usage = TEAM_TABS.find((tab) => tab.key === 'usage');
    expect(usage?.enabled).toBe(true);
    expect(visibleTeamTabs('owner').map((tab) => tab.key)).toEqual([
      'members',
      'shared',
      'usage',
      'settings',
    ]);
    expect(visibleTeamTabs('admin').map((tab) => tab.key)).toEqual([
      'members',
      'shared',
      'usage',
      'settings',
    ]);
    expect(visibleTeamTabs('editor').map((tab) => tab.key)).toEqual([
      'members',
      'shared',
    ]);
  });

  it('checks live demotion, explicit ownership and the legacy owner id', () => {
    const old = { id: 't1', name: 'Support', slug: 'support', owner_id: 'me' };
    expect(ownsTeam(old, 'admin', 'me')).toBe(true);
    expect(ownsTeam({ ...old, is_owner: false }, 'admin', 'me')).toBe(false);
    expect(
      ownsTeam({ ...old, role: 'owner', is_owner: true }, 'admin', 'me'),
    ).toBe(false);
    expect(ownsTeam(old, 'editor', 'me')).toBe(false);
    expect(ownsTeam(old, 'admin', 'someone')).toBe(false);
  });

  it('puts the tab in the path, and Members at the team root', () => {
    expect(teamPath('t1')).toBe('/teams/t1');
    expect(teamPath('t1', 'members')).toBe('/teams/t1');
    expect(teamPath('t1', 'settings')).toBe('/teams/t1/settings');
  });
});

describe('TeamDetail', () => {
  let container: HTMLDivElement;
  let root: Root;

  const setTeam = (over: Record<string, unknown> = {}) => {
    mockState.teams.teams = [
      {
        id: 't1',
        name: 'Operations',
        slug: 'operations',
        owner_id: 'me',
        is_owner: true,
        role: 'owner',
        member_role: 'team_admin',
        member_count: 12,
        ...over,
      },
    ];
  };

  beforeEach(() => {
    setTeam();
    mockState.teams.error = null;
    listGrants.mockReset().mockResolvedValue({ grants: [], role: null });
    mockDispatch.mockClear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = async (path: string) => {
    act(() => {
      root.render(
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/teams/*" element={<Teams />} />
          </Routes>
          <Where />
        </MemoryRouter>,
      );
    });
    await flush();
  };

  const tabLinks = () =>
    Array.from(
      body().querySelectorAll<HTMLElement>(
        '[data-slot="action-bar-lead"] nav[aria-label="settings.teams.tabs.label"] [data-slot="nav-tab"]',
      ),
    );
  const where = () =>
    body().querySelector('[data-testid="where"]')?.textContent;

  it('opens on Members, with a tab per page the role may open', async () => {
    await render('/teams/t1');
    expect(body().querySelector('[aria-haspopup="menu"]')).not.toBeNull();
    expect(tabLinks().map((tab) => tab.textContent)).toEqual([
      'settings.teams.tabs.members',
      'settings.teams.tabs.shared',
      'settings.teams.tabs.usage',
      'settings.teams.tabs.settings',
    ]);
    expect(tabLinks()[0].getAttribute('aria-current')).toBe('page');
    expect(body().querySelector('[data-testid="tab-members"]')).not.toBeNull();
  });

  it('reads the tab from the URL', async () => {
    await render('/teams/t1/shared');
    expect(tabLinks()[1].getAttribute('aria-current')).toBe('page');
    expect(body().querySelector('[data-testid="tab-shared"]')).not.toBeNull();
    expect(body().querySelector('[data-testid="tab-members"]')).toBeNull();
  });

  it('links each tab to its own path', async () => {
    await render('/teams/t1');
    const shared = tabLinks()[1].closest('a') ?? tabLinks()[1];
    expect(shared.getAttribute('href')).toBe('/teams/t1/shared');
    act(() => (shared as HTMLAnchorElement).click());
    await flush();
    expect(where()).toBe('/teams/t1/shared');
  });

  const leaveDialog = () =>
    Array.from(body().querySelectorAll<HTMLElement>('[role="dialog"]')).find(
      (el) => el.textContent?.includes('components.unsavedChanges.leaveTitle'),
    );
  const dialogButton = (label: string) =>
    Array.from(leaveDialog()!.querySelectorAll('button')).find(
      (el) => el.textContent === label,
    )!;
  const editSettings = () =>
    act(() =>
      body()
        .querySelector<HTMLButtonElement>('[data-testid="settings-edit"]')!
        .click(),
    );

  it('asks before a tab link leaves unsaved Settings, and Leave goes', async () => {
    await render('/teams/t1/settings');
    editSettings();
    const members = tabLinks()[0].closest('a') ?? tabLinks()[0];
    act(() => (members as HTMLAnchorElement).click());
    await flush();
    expect(where()).toBe('/teams/t1/settings');
    expect(leaveDialog()).toBeDefined();
    act(() => dialogButton('components.unsavedChanges.leave').click());
    await flush();
    expect(where()).toBe('/teams/t1');
    expect(leaveDialog()).toBeUndefined();
  });

  it('Cancel on the leave prompt stays on Settings', async () => {
    await render('/teams/t1/settings');
    editSettings();
    const members = tabLinks()[0].closest('a') ?? tabLinks()[0];
    act(() => (members as HTMLAnchorElement).click());
    await flush();
    act(() => dialogButton('cancel').click());
    await flush();
    expect(where()).toBe('/teams/t1/settings');
    expect(leaveDialog()).toBeUndefined();
  });

  it('asks before the crumb leaves unsaved Settings for the teams list', async () => {
    await render('/teams/t1/settings');
    editSettings();
    act(() =>
      body().querySelector<HTMLButtonElement>('[data-testid="crumb"]')!.click(),
    );
    await flush();
    expect(where()).toBe('/teams/t1/settings');
    act(() => dialogButton('components.unsavedChanges.leave').click());
    await flush();
    expect(where()).toBe('/teams');
  });

  const saveDialog = () =>
    Array.from(body().querySelectorAll<HTMLElement>('[role="dialog"]')).find(
      (el) => el.textContent?.includes('components.unsavedChanges.saveTitle'),
    );

  it('offers Save when the Settings edit can be saved: saves, then goes', async () => {
    saveSettings.mockClear();
    await render('/teams/t1/settings');
    act(() =>
      body()
        .querySelector<HTMLButtonElement>(
          '[data-testid="settings-edit-savable"]',
        )!
        .click(),
    );
    act(() =>
      body().querySelector<HTMLButtonElement>('[data-testid="crumb"]')!.click(),
    );
    await flush();
    const dialog = saveDialog()!;
    expect(dialog.textContent).toContain(
      'components.unsavedChanges.saveDescriptionNamed(Operations)',
    );
    const save = Array.from(dialog.querySelectorAll('button')).find(
      (el) => el.textContent === 'components.unsavedChanges.save',
    )!;
    await act(async () => save.click());
    await flush();
    expect(saveSettings).toHaveBeenCalledTimes(1);
    expect(where()).toBe('/teams');
  });

  it('leaves a clean Settings tab without asking', async () => {
    await render('/teams/t1/settings');
    const members = tabLinks()[0].closest('a') ?? tabLinks()[0];
    act(() => (members as HTMLAnchorElement).click());
    await flush();
    expect(where()).toBe('/teams/t1');
    expect(leaveDialog()).toBeUndefined();
  });

  it('gives a Viewer no Settings tab, and its path goes to Members', async () => {
    setTeam({ role: 'viewer', member_role: 'team_member', is_owner: false });
    await render('/teams/t1/settings');
    expect(where()).toBe('/teams/t1');
    expect(tabLinks().map((tab) => tab.textContent)).toEqual([
      'settings.teams.tabs.members',
      'settings.teams.tabs.shared',
    ]);
    expect(
      body()
        .querySelector('[data-testid="tab-members"]')
        ?.getAttribute('data-role'),
    ).toBe('viewer');
  });

  it('opens the Usage tab for the owner', async () => {
    await render('/teams/t1/usage');
    expect(where()).toBe('/teams/t1/usage');
    expect(
      body()
        .querySelector('[data-testid="tab-usage"]')
        ?.getAttribute('data-role'),
    ).toBe('owner');
  });

  it("sends an Editor's Usage path to Members", async () => {
    setTeam({ role: 'editor', member_role: 'team_member', is_owner: false });
    await render('/teams/t1/usage');
    expect(where()).toBe('/teams/t1');
    expect(body().textContent).not.toContain('settings.teams.tabs.usage');
  });

  it("takes the caller's live role from the grants answer", async () => {
    setTeam({ role: 'viewer', member_role: 'team_member', is_owner: false });
    listGrants.mockResolvedValue({
      grants: [],
      role: 'admin',
      team_role: 'team_admin',
    });
    await render('/teams/t1/settings');
    expect(where()).toBe('/teams/t1/settings');
    expect(
      body()
        .querySelector('[data-testid="tab-settings"]')
        ?.getAttribute('data-role'),
    ).toBe('admin');
  });

  it('reads the role again after you change your own, so the old controls go', async () => {
    setTeam({ role: 'admin', member_role: 'team_admin', is_owner: false });
    listGrants.mockResolvedValue({ grants: [], role: 'admin' });
    await render('/teams/t1');
    expect(tabLinks().map((tab) => tab.textContent)).toContain(
      'settings.teams.tabs.settings',
    );
    // A non-owner Admin demoted themselves to Editor.
    listGrants.mockResolvedValue({ grants: [], role: 'editor' });
    act(() =>
      body()
        .querySelector<HTMLButtonElement>('[data-testid="own-role"]')!
        .click(),
    );
    await flush();
    expect(tabLinks().map((tab) => tab.textContent)).toEqual([
      'settings.teams.tabs.members',
      'settings.teams.tabs.shared',
    ]);
    expect(
      body()
        .querySelector('[data-testid="tab-members"]')
        ?.getAttribute('data-role'),
    ).toBe('editor');
  });

  it("drops a late answer for the team you left, so its role doesn't land on the next team's page", async () => {
    setTeam({ role: 'viewer', member_role: 'team_member', is_owner: false });
    mockState.teams.teams.push({
      ...mockState.teams.teams[0],
      id: 't2',
      name: 'Dev',
      slug: 'dev',
    });
    let answerFirst: (value: unknown) => void = () => {};
    listGrants.mockImplementation((teamId: string) =>
      teamId === 't1'
        ? new Promise((resolve) => {
            answerFirst = resolve;
          })
        : Promise.resolve({ grants: [], role: 'viewer' }),
    );
    await render('/teams/t1');
    act(() => navigateTo!('/teams/t2'));
    await flush();
    // The first team, where the caller is an Admin, answers last.
    answerFirst({ grants: [], role: 'admin', team_role: 'team_admin' });
    await flush();
    expect(where()).toBe('/teams/t2');
    expect(tabLinks().map((tab) => tab.textContent)).toEqual([
      'settings.teams.tabs.members',
      'settings.teams.tabs.shared',
    ]);
  });

  it('says so when the team is not one of yours', async () => {
    await render('/teams/nope');
    expect(body().textContent).toContain('settings.teams.detail.notFound');
    expect(tabLinks()).toHaveLength(0);
  });

  it('opens a team the old way (navigation state) at its own path', async () => {
    act(() => {
      root.render(
        <MemoryRouter
          initialEntries={[{ pathname: '/teams', state: { openTeamId: 't1' } }]}
        >
          <Routes>
            <Route path="/teams/*" element={<Teams />} />
          </Routes>
          <Where />
        </MemoryRouter>,
      );
    });
    await flush();
    expect(where()).toBe('/teams/t1');
  });
});
