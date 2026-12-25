const userService = vi.hoisted(() => ({
  getSharedAgent: vi.fn(),
  getAgent: vi.fn(),
}));
vi.mock('../api/services/userService', () => ({ default: userService }));

import { resolveConversationRoute } from './conversationRoute';

const respond = (ok: boolean, body: unknown = {}) => ({
  ok,
  json: () => Promise.resolve(body),
});

beforeEach(() => {
  userService.getSharedAgent.mockReset();
  userService.getAgent.mockReset();
});

describe('resolveConversationRoute', () => {
  it('opens a chat without an agent on its own', async () => {
    expect(await resolveConversationRoute('c1', {}, 't')).toEqual({
      path: '/c/c1',
      agent: null,
    });
    expect(userService.getAgent).not.toHaveBeenCalled();
  });

  it("opens someone else's agent on its link page when the link is shown", async () => {
    userService.getSharedAgent.mockResolvedValue(
      respond(true, { shared_token: 'tok' }),
    );
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: true, shared_token: 'tok' },
      't',
    );
    expect(route).toEqual({ path: '/agents/shared/tok', agent: null });
    expect(userService.getSharedAgent).toHaveBeenCalledWith('tok', 't');
    expect(userService.getAgent).not.toHaveBeenCalled();
  });

  it('opens a chat whose link is withheld with the agent the reader may read', async () => {
    const agent = { id: 'a1', name: 'Team helper', shared_token: '' };
    userService.getAgent.mockResolvedValue(respond(true, agent));
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: true, shared_token: null },
      't',
    );
    expect(route).toEqual({ path: '/agents/a1/c/c1', agent });
    expect(userService.getSharedAgent).not.toHaveBeenCalled();
  });

  it('falls back to the agent when its link no longer opens', async () => {
    userService.getSharedAgent.mockResolvedValue(respond(false));
    userService.getAgent.mockResolvedValue(respond(false));
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: true, shared_token: 'old' },
      't',
    );
    expect(route).toEqual({ path: '/c/c1', agent: null });
    expect(userService.getAgent).toHaveBeenCalledWith('a1', 't');
  });

  it('opens a chat on an agent the reader cannot read on its own', async () => {
    userService.getAgent.mockResolvedValue(respond(false));
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: true },
      't',
    );
    expect(route).toEqual({ path: '/c/c1', agent: null });
  });

  it('opens the chat on its own when the agent lookup fails', async () => {
    userService.getAgent.mockRejectedValue(new Error('network down'));
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: true },
      't',
    );
    expect(route).toEqual({ path: '/c/c1', agent: null });
  });

  it('opens the chat on its own when the agent answer is unreadable', async () => {
    userService.getAgent.mockResolvedValue({
      ok: true,
      json: () => Promise.reject(new SyntaxError('bad json')),
    });
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: true },
      't',
    );
    expect(route).toEqual({ path: '/c/c1', agent: null });
  });

  it('falls back to the agent when the link lookup fails', async () => {
    const agent = { id: 'a1', shared_token: '' };
    userService.getSharedAgent.mockRejectedValue(new Error('network down'));
    userService.getAgent.mockResolvedValue(respond(true, agent));
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: true, shared_token: 'tok' },
      't',
    );
    expect(route).toEqual({ path: '/agents/a1/c/c1', agent });
  });

  it("opens the owner's published agent on its link page", async () => {
    userService.getAgent.mockResolvedValue(
      respond(true, { id: 'a1', shared_token: 'tok' }),
    );
    const route = await resolveConversationRoute(
      'c1',
      { agent_id: 'a1', is_shared_usage: false },
      't',
    );
    expect(route).toEqual({ path: '/agents/shared/tok', agent: null });
  });
});
