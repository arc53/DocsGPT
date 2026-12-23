import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: { nodes?: number; limit?: number }) =>
      values?.limit ? `${key} ${values.nodes}/${values.limit}` : key,
  }),
}));

const mocks = vi.hoisted(() => ({
  dispatch: vi.fn(),
  goToLevel: vi.fn(),
  deleteAgent: vi.fn(),
  exportAgent: vi.fn(),
  getWorkflowNodeCount: vi.fn(),
  downloadBlob: vi.fn(),
  limits: { visits: 50, fileNodes: 50 },
  submitResult: undefined as void | Promise<unknown>,
}));

vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({
      preference: { token: null, agents: [], workflowLimits: mocks.limits },
    }),
  useDispatch: () => mocks.dispatch,
}));

vi.mock('../api/services/userService', () => ({
  default: {
    deleteAgent: mocks.deleteAgent,
    exportAgent: mocks.exportAgent,
    getWorkflowNodeCount: mocks.getWorkflowNodeCount,
  },
}));
vi.mock('../utils/browserUtils', () => ({ downloadBlob: mocks.downloadBlob }));

vi.mock('../navigation/SidebarLevelProvider', () => ({
  useSidebarLevel: () => ({ goToLevel: mocks.goToLevel }),
}));

vi.mock('../components/folders/MoveToFolderModal', () => ({
  default: () => null,
}));
// The Share dialog's props, from its last render.
const share = vi.hoisted(() => ({
  props: null as null | { onMoved?: () => void },
}));
vi.mock('../teams/ShareToTeamModal', () => ({
  default: (props: { onMoved?: () => void }) => {
    share.props = props;
    return null;
  },
}));
vi.mock('../workspace/move/useMoveToWorkspace', () => ({
  useMoveToWorkspace: () => ({ menuOption: () => null, dialog: null }),
}));
vi.mock('../modals/ConfirmationModal', () => ({
  default: ({
    modalState,
    handleSubmit,
    error,
  }: {
    modalState: string;
    handleSubmit: () => void | Promise<unknown>;
    error?: string;
  }) =>
    modalState === 'ACTIVE' ? (
      <>
        <button
          type="button"
          data-testid="confirm"
          onClick={() => {
            const result = handleSubmit();
            // Mark it handled; the tests assert on it afterwards.
            if (result) result.catch(() => undefined);
            mocks.submitResult = result;
          }}
        />
        <p data-testid="confirm-error">{error}</p>
      </>
    ) : null,
}));

import AgentCard from './AgentCard';
import type { Agent } from './types';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const OWNER_ACTIONS = [
  'delete',
  'edit',
  'edit_policy',
  'export',
  'manage_access_details',
  'manage_schedules',
  'manage_settings',
  'move_folder',
  'pin',
  'publish',
  'share',
  'use',
  'view',
  'view_logs',
];
const EDITOR_ACTIONS = [
  'edit',
  'edit_policy',
  'export',
  'manage_access_details',
  'manage_schedules',
  'pin',
  'publish',
  'use',
  'view',
  'view_logs',
];
const VIEWER_ACTIONS = ['pin', 'use'];

const agentWith = (
  access: 'owner' | 'editor' | 'viewer',
  allowed: string[],
): Agent =>
  ({
    id: 'a1',
    name: 'Deal Desk',
    description: 'Researches deals',
    status: 'published',
    agent_type: 'classic',
    ownership: access === 'owner' ? 'user' : 'team',
    team_access: access === 'owner' ? null : access,
    access,
    allowed_actions: allowed,
  }) as Agent;

describe('AgentCard menu', () => {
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
    mocks.dispatch.mockClear();
    mocks.deleteAgent.mockReset();
    mocks.getWorkflowNodeCount.mockReset();
    mocks.exportAgent.mockReset();
    mocks.downloadBlob.mockClear();
    mocks.limits.fileNodes = 50;
  });

  const render = async (agent: Agent, section: string) => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <AgentCard agent={agent} agents={[agent]} section={section} />
        </MemoryRouter>,
      );
    });
  };

  const openMenu = async () => {
    const trigger = container.querySelector<HTMLButtonElement>(
      'button[aria-label="agents.card.actions"]',
    );
    if (!trigger) return [];
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
    });
    return Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    );
  };

  const menuLabels = async () =>
    (await openMenu()).map((item) => item.textContent);

  it('gives the owner the full menu', async () => {
    await render(agentWith('owner', OWNER_ACTIONS), 'user');
    expect(await menuLabels()).toEqual([
      'agents.form.buttons.logs',
      'agents.edit',
      'agents.exportAgent',
      'agents.shareWithTeam',
      'agents.card.pin',
      'folders.moveToFolder',
      'agents.form.buttons.delete',
    ]);
  });

  it('gives an editor Logs, Edit, Export and Pin', async () => {
    await render(agentWith('editor', EDITOR_ACTIONS), 'sharedWithYou');
    expect(await menuLabels()).toEqual([
      'agents.form.buttons.logs',
      'agents.edit',
      'agents.exportAgent',
      'agents.card.pin',
    ]);
  });

  it('brings Share and Delete back for an editor the owner allows', async () => {
    await render(
      agentWith('editor', [...EDITOR_ACTIONS, 'share', 'delete']),
      'sharedWithYou',
    );
    expect(await menuLabels()).toEqual([
      'agents.form.buttons.logs',
      'agents.edit',
      'agents.exportAgent',
      'agents.shareWithTeam',
      'agents.card.pin',
      'agents.form.buttons.delete',
    ]);
  });

  it('swaps Edit for View (Eye) when the role can open but not edit', async () => {
    await render(agentWith('viewer', ['use', 'pin', 'view']), 'sharedWithYou');
    const items = await openMenu();
    const view = items.find((i) => i.textContent === 'agents.view');
    expect(view).toBeDefined();
    expect(view?.querySelector('svg')?.getAttribute('class')).toContain(
      'lucide-eye',
    );
    expect(items.map((i) => i.textContent)).not.toContain('agents.edit');
  });

  it('shows the role on a shared tile in its meta line, not as a pill', async () => {
    await render(agentWith('editor', EDITOR_ACTIONS), 'sharedWithYou');
    const role = container.querySelector<HTMLElement>(
      '[data-testid="role-meta"]',
    );
    expect(role?.textContent).toBe('teamAccess.editor');
    expect(role?.closest('[data-slot="card-footer"]')).not.toBeNull();
    expect(container.querySelector('[data-slot="badge"]')).toBeNull();
  });

  it('shows no role on an own agent', async () => {
    await render(agentWith('owner', OWNER_ACTIONS), 'user');
    expect(container.querySelector('[data-testid="role-meta"]')).toBeNull();
    expect(container.querySelector('[data-slot="card-footer"]')).toBeNull();
  });

  // A team role never has `share`; the dialog shows any member where the
  // item's access comes from.
  it("offers Share on a team's agent to a Viewer, to see who has access", async () => {
    await render(
      {
        ...agentWith('viewer', VIEWER_ACTIONS),
        origin: 'team',
        workspace: { kind: 'team', team_id: 't1' },
      } as Agent,
      'user',
    );
    expect(await menuLabels()).toContain('agents.shareWithTeam');
  });

  it("reloads the list when the Share dialog's offer moves the agent", async () => {
    const onMovedToWorkspace = vi.fn();
    const agent = agentWith('owner', OWNER_ACTIONS);
    // Not a plain assignment, which would narrow `props` to null below.
    Object.assign(share, { props: null });
    await act(async () => {
      root.render(
        <MemoryRouter>
          <AgentCard
            agent={agent}
            agents={[agent]}
            section="user"
            onMovedToWorkspace={onMovedToWorkspace}
          />
        </MemoryRouter>,
      );
    });
    const items = await openMenu();
    await act(async () =>
      items.find((i) => i.textContent === 'agents.shareWithTeam')!.click(),
    );
    expect(share.props?.onMoved).toBeTypeOf('function');
    act(() => share.props!.onMoved!());
    expect(onMovedToWorkspace).toHaveBeenCalledTimes(1);
  });

  it('gives a viewer Pin only', async () => {
    await render(agentWith('viewer', VIEWER_ACTIONS), 'sharedWithYou');
    expect(await menuLabels()).toEqual(['agents.card.pin']);
  });

  it('adds Logs for a viewer when the owner shares logs', async () => {
    await render(
      agentWith('viewer', [...VIEWER_ACTIONS, 'view_logs']),
      'sharedWithYou',
    );
    expect(await menuLabels()).toEqual([
      'agents.form.buttons.logs',
      'agents.card.pin',
    ]);
  });

  it('shows no menu to a viewer of a draft', async () => {
    await render(
      { ...agentWith('viewer', VIEWER_ACTIONS), status: 'draft' },
      'sharedWithYou',
    );
    expect(
      container.querySelector('button[aria-label="agents.card.actions"]'),
    ).toBeNull();
  });

  it('marks a draft with a neutral Draft pill, as the workflow builder does', async () => {
    await render(
      { ...agentWith('owner', OWNER_ACTIONS), status: 'draft' },
      'user',
    );
    const badge = container.querySelector('[data-slot="badge"]');
    expect(badge?.getAttribute('data-variant')).toBe('neutral');
    expect(badge?.textContent).toBe('agents.card.draft');
    expect(container.textContent).not.toContain('(agents.card.draft)');
  });

  it('treats an own agent without access fields as the owner', async () => {
    const own = {
      ...agentWith('owner', []),
      access: undefined,
      allowed_actions: undefined,
    } as Agent;
    await render(own, 'user');
    expect(await menuLabels()).toHaveLength(7);
  });

  it('offers Logs on an own draft (its preview runs) but not Pin', async () => {
    await render(
      { ...agentWith('owner', OWNER_ACTIONS), status: 'draft' },
      'user',
    );
    const labels = await menuLabels();
    expect(labels).toContain('agents.form.buttons.logs');
    expect(labels).not.toContain('agents.card.pin');
    expect(labels).toContain('agents.edit');
  });

  it('gives Discovered cards Pin and Remove; the card itself opens the agent', async () => {
    await render(
      {
        ...agentWith('viewer', VIEWER_ACTIONS),
        shared_token: 'tok',
      },
      'shared',
    );
    expect(await menuLabels()).toEqual([
      'agents.card.pin',
      'agents.card.remove',
    ]);
  });

  it('opens the chat when a viewer clicks a published card', async () => {
    await render(agentWith('viewer', VIEWER_ACTIONS), 'sharedWithYou');
    await act(async () =>
      container
        .querySelector<HTMLElement>('[data-slot="card"] > button')!
        .click(),
    );
    expect(mocks.dispatch).toHaveBeenCalledWith(
      expect.objectContaining({ type: 'preference/setSelectedAgent' }),
    );
  });

  // Another team's agent shared with this team: the receivers chat with it
  // and pin it, nothing more.
  const received = (): Agent => ({
    ...agentWith('viewer', VIEWER_ACTIONS),
    ownership: 'team',
    origin: 'team_shared',
    workspace: { kind: 'team', team_id: 'dev' },
    shared_from: { team_id: 'ops', name: 'Operations' },
  });

  it("offers only Pin (and who has access) on another team's agent", async () => {
    await render(received(), 'teamShared');
    expect(await menuLabels()).toEqual([
      'agents.shareWithTeam',
      'agents.card.pin',
    ]);
  });

  it('names the team a shared agent comes from, with no role', async () => {
    await render(received(), 'teamShared');
    expect(
      container.querySelector('[data-testid="shared-from-meta"]')?.textContent,
    ).toBe('workspace.page.sharedFromTeams.from');
    expect(container.querySelector('[data-testid="role-meta"]')).toBeNull();
    expect(container.querySelector('[data-testid="creator-meta"]')).toBeNull();
  });

  it("opens the chat with another team's published agent", async () => {
    await render(received(), 'teamShared');
    await act(async () =>
      container
        .querySelector<HTMLElement>('[data-slot="card"] > button')!
        .click(),
    );
    expect(mocks.dispatch).toHaveBeenCalledWith(
      expect.objectContaining({ type: 'preference/setSelectedAgent' }),
    );
  });

  it.each([
    [
      [{ type: 'tool', id: 't1', name: 'Search', reason: 'access' }],
      'agents.exportBlocked.access',
    ],
    // An older API lists no items.
    [undefined, 'agents.exportAccessRequired'],
  ])('explains what blocks an export (%j)', async (items, expected) => {
    mocks.exportAgent.mockResolvedValue({
      ok: false,
      json: async () => ({
        error: 'export_access_required',
        message: 'Server text',
        items,
      }),
    });
    await render(agentWith('owner', OWNER_ACTIONS), 'user');
    const menu = await openMenu();
    await act(async () =>
      menu.find((i) => i.textContent === 'agents.exportAgent')!.click(),
    );
    await act(async () => undefined);
    expect(document.body.textContent).toContain(expected);
    expect(document.body.textContent).not.toContain('Server text');
  });

  const exportWorkflow = async (nodes: number) => {
    mocks.getWorkflowNodeCount.mockResolvedValue({
      ok: true,
      json: async () => ({ data: { node_count: nodes } }),
    });
    await render(
      {
        ...agentWith('owner', OWNER_ACTIONS),
        agent_type: 'workflow',
        workflow: 'w1',
      },
      'user',
    );
    const items = await openMenu();
    await act(async () =>
      items.find((i) => i.textContent === 'agents.exportAgent')!.click(),
    );
    expect(mocks.getWorkflowNodeCount).toHaveBeenCalledWith('w1', null);
  };

  it.each([
    [50, 50],
    [51, 50],
    [200, 200],
    [200, 125],
  ])(
    'checks all %i saved nodes against the effective file limit of %i before export',
    async (nodes, limit) => {
      mocks.limits.fileNodes = limit;
      mocks.exportAgent.mockResolvedValue({
        ok: true,
        text: async () => 'spec: {}',
      });
      await exportWorkflow(nodes);
      if (nodes > limit) {
        expect(mocks.exportAgent).not.toHaveBeenCalled();
        expect(mocks.downloadBlob).not.toHaveBeenCalled();
        expect(document.body.textContent).toContain(
          `agents.workflow.limits.fileOver ${nodes}/${limit}`,
        );
      } else {
        expect(mocks.exportAgent).toHaveBeenCalledWith('a1', null);
        expect(mocks.downloadBlob).toHaveBeenCalledTimes(1);
      }
    },
  );

  it('uses the limit returned with the saved count after a server upgrade', async () => {
    mocks.getWorkflowNodeCount.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ data: { node_count: 51, file_node_limit: 200 } }),
    });
    mocks.exportAgent.mockResolvedValue({
      ok: true,
      text: async () => 'spec: {}',
    });
    await exportWorkflow(51);
    expect(mocks.downloadBlob).toHaveBeenCalledTimes(1);
  });

  it('uses the server count if the graph changed between the check and export', async () => {
    mocks.exportAgent.mockResolvedValue({
      ok: false,
      json: async () => ({
        code: 'workflow_file_node_limit',
        nodes: 51,
        limit: 50,
      }),
    });
    await exportWorkflow(49);
    expect(mocks.downloadBlob).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain(
      'agents.workflow.limits.fileOver 51/50',
    );
  });

  it('also checks an older API response with the whole graph', async () => {
    mocks.getWorkflowNodeCount.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ data: { nodes: Array.from({ length: 125 }) } }),
    });
    await exportWorkflow(125);
    expect(mocks.exportAgent).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain(
      'agents.workflow.limits.fileOver 125/50',
    );
  });

  it("says a locked team's agent can't be exported, in the app's words", async () => {
    mocks.exportAgent.mockResolvedValue({
      ok: false,
      json: () => Promise.resolve({ error: 'team_locked' }),
    });
    await render(agentWith('owner', OWNER_ACTIONS), 'user');
    const items = await openMenu();
    await act(async () =>
      items.find((i) => i.textContent === 'agents.exportAgent')!.click(),
    );
    await act(async () => undefined);
    expect(document.body.textContent).toContain(
      'settings.teams.errors.teamLocked',
    );
    expect(mocks.getWorkflowNodeCount).not.toHaveBeenCalled();
  });

  const confirmDelete = async () => {
    const items = await openMenu();
    await act(async () =>
      items
        .find((i) => i.textContent === 'agents.form.buttons.delete')!
        .click(),
    );
    await act(async () =>
      container.querySelector<HTMLElement>('[data-testid="confirm"]')!.click(),
    );
  };

  it('keeps a refused delete in the dialog with the server message', async () => {
    mocks.deleteAgent.mockResolvedValue({
      ok: false,
      json: () => Promise.resolve({ message: 'Only the owner can delete' }),
    });
    await render(agentWith('owner', OWNER_ACTIONS), 'user');
    await confirmDelete();
    await expect(mocks.submitResult).rejects.toThrow();
    await act(async () => undefined);
    expect(
      container.querySelector('[data-testid="confirm-error"]')!.textContent,
    ).toBe('Only the owner can delete');
    expect(mocks.dispatch).not.toHaveBeenCalledWith(
      expect.objectContaining({ type: 'actionToast/showActionToast' }),
    );
  });

  it('returns the delete promise and drops the card on success', async () => {
    mocks.deleteAgent.mockResolvedValue({ ok: true });
    const updateAgents = vi.fn();
    const agent = agentWith('owner', OWNER_ACTIONS);
    await act(async () => {
      root.render(
        <MemoryRouter>
          <AgentCard
            agent={agent}
            agents={[agent]}
            section="user"
            updateAgents={updateAgents}
          />
        </MemoryRouter>,
      );
    });
    await confirmDelete();
    expect(mocks.submitResult).toBeInstanceOf(Promise);
    await expect(mocks.submitResult).resolves.toBeUndefined();
    expect(updateAgents).toHaveBeenCalledWith([]);
  });

  // DESIGN "A clickable card that holds a link": a stretched button opens
  // the agent; the menu and badge are siblings above it, never inside it.
  describe('open target', () => {
    const card = () =>
      container.querySelector<HTMLElement>('[data-slot="card"]')!;
    const target = () =>
      card().querySelector<HTMLButtonElement>(':scope > button');
    const menu = () =>
      container.querySelector<HTMLButtonElement>(
        'button[aria-label="agents.card.actions"]',
      )!;

    it('opens a published agent through a stretched button', async () => {
      await render(agentWith('owner', OWNER_ACTIONS), 'user');
      expect(container.querySelector('[role="button"]')).toBeNull();
      expect(card().dataset.interactive).toBe('within');
      const button = target()!;
      expect(button.type).toBe('button');
      expect(button.className).toContain('after:absolute');
      // Named by the title alone; the description stays readable text.
      expect(button.textContent).toBe('Deal Desk');
      await act(async () => button.click());
      expect(mocks.dispatch).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'preference/setSelectedAgent' }),
      );
    });

    it('keeps the menu a sibling of the target, not a direct card child', async () => {
      await render(agentWith('owner', OWNER_ACTIONS), 'user');
      expect(target()!.contains(menu())).toBe(false);
      expect(menu().parentElement).not.toBe(card());
      expect(menu().parentElement!.className).toContain('z-10');
    });

    it('reaches the target before the menu and hides the avatar from AT', async () => {
      await render(agentWith('owner', OWNER_ACTIONS), 'user');
      const buttons = Array.from(card().querySelectorAll('button'));
      expect(buttons.indexOf(target()!)).toBeLessThan(buttons.indexOf(menu()));
      expect(card().querySelector('img')?.getAttribute('alt')).toBe('');
    });

    it('has no target on a draft', async () => {
      await render(
        { ...agentWith('owner', OWNER_ACTIONS), status: 'draft' },
        'user',
      );
      expect(target()).toBeNull();
      expect(card().dataset.interactive).toBeUndefined();
      expect(
        container.querySelector('[data-slot="card-title"]')?.textContent,
      ).toBe('Deal Desk');
    });

    it('opens a Discovered agent through the target', async () => {
      await render(
        { ...agentWith('viewer', VIEWER_ACTIONS), shared_token: 'tok' },
        'shared',
      );
      expect(target()).not.toBeNull();
    });
  });
});
