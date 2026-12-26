/**
 * Chats on an agent that has a public link.
 *
 * An agent's public link token (`agents.shared_token`) belongs to the agent.
 * It must never be copied onto the chats people start with it:
 * `conversations.shared_token` is unique, so a copy lets only one chat per
 * agent save and every later one fails to persist after the model has
 * already answered (and billed).
 *
 * Everyone who is not the agent's owner chats as "shared usage": the people
 * on a team agent (its owner is the team's principal, so admins too), people
 * a personal agent is shared with through a team, and signed-in link users.
 * Each case below starts several chats and checks that every turn is saved,
 * that each turn is billed once to the right payer in the right workspace,
 * and that the conversation API only hands the agent's link to someone who
 * may see it.
 */

import * as playwright from '@playwright/test';
const { expect, test } = playwright;

import type { APIRequestContext } from '@playwright/test';

import { newUserContext, signJwt } from '../../helpers/auth.js';
import { pg } from '../../helpers/db.js';
import { resetDb } from '../../helpers/reset.js';
import { conversationLink } from '../../helpers/sidebar.js';
import { parseSseFrames, answerText } from '../../helpers/streaming.js';

const API_URL = process.env.API_URL ?? 'http://127.0.0.1:7099';

interface Person {
  sub: string;
  api: APIRequestContext;
}

interface ConversationRow {
  id: string;
  user_id: string;
  is_shared_usage: boolean;
  shared_token: string | null;
  team_id: string | null;
  messages: number;
  answered: number;
}

interface UsageRow {
  user_id: string | null;
  team_id: string | null;
  run_kind: string | null;
  request_id: string | null;
}

const opened: APIRequestContext[] = [];

async function person(name: string, workspace?: string): Promise<Person> {
  const sub = `${name}-${Math.random().toString(36).slice(2, 8)}`;
  await pg.query('INSERT INTO users (user_id) VALUES ($1) ON CONFLICT DO NOTHING', [sub]);
  const api = await playwright.request.newContext({
    baseURL: API_URL,
    extraHTTPHeaders: {
      Authorization: `Bearer ${signJwt(sub)}`,
      ...(workspace ? { 'X-DocsGPT-Workspace': workspace } : {}),
    },
  });
  opened.push(api);
  return { sub, api };
}

/** The same person, with every request naming `workspace`. */
async function inWorkspace(who: Person, workspace: string): Promise<Person> {
  const api = await playwright.request.newContext({
    baseURL: API_URL,
    extraHTTPHeaders: {
      Authorization: `Bearer ${signJwt(who.sub)}`,
      'X-DocsGPT-Workspace': workspace,
    },
  });
  opened.push(api);
  return { sub: who.sub, api };
}

async function createTeam(admin: Person): Promise<string> {
  const res = await admin.api.post('/api/teams', { data: { name: 'Support' } });
  expect(res.status(), await res.text()).toBe(201);
  return ((await res.json()) as { team: { id: string } }).team.id;
}

async function addMember(admin: Person, teamId: string, who: Person, role: string): Promise<void> {
  const res = await admin.api.post(`/api/teams/${teamId}/members`, {
    data: { user_id: who.sub, role },
  });
  expect(res.status(), await res.text()).toBe(200);
}

/** A published classic agent with no source, in the workspace `owner.api` names. */
async function createAgent(owner: Person, name: string): Promise<{ id: string; key: string }> {
  const res = await owner.api.post('/api/create_agent', {
    headers: { 'Content-Type': undefined as unknown as string },
    multipart: {
      name,
      description: `${name} agent`,
      status: 'published',
      agent_type: 'classic',
      chunks: '2',
      retriever: 'classic',
      prompt_id: 'default',
    },
  });
  expect(res.status(), await res.text()).toBe(201);
  return (await res.json()) as { id: string; key: string };
}

async function setLink(owner: Person, agentId: string, shared: boolean): Promise<string | null> {
  const res = await owner.api.put('/api/share_agent', { data: { id: agentId, shared } });
  expect(res.status(), await res.text()).toBe(200);
  return ((await res.json()) as { shared_token: string | null }).shared_token;
}

/** Open the agent's link as a signed-in person (records it in their shared agents). */
async function openLink(who: Person, token: string): Promise<void> {
  const res = await who.api.get(`/api/shared_agent?token=${encodeURIComponent(token)}`);
  expect(res.status(), await res.text()).toBe(200);
}

interface Turn {
  conversationId: string;
  answer: string;
}

/** One chat turn over `/stream`; fails the test on an error frame or a missing id. */
async function chat(
  who: Person,
  body: Record<string, unknown>,
): Promise<Turn> {
  // What the web app sends for a chat it lists in the sidebar.
  const res = await who.api.post('/stream', {
    data: { save_conversation: true, visibility: 'listed', ...body },
  });
  const text = await res.text();
  expect(res.status(), text).toBe(200);
  const frames = parseSseFrames(text);
  const errors = frames.filter((f) => f.data?.type === 'error');
  expect(errors, `stream errored: ${text}`).toEqual([]);
  const idFrame = frames.find((f) => f.data?.type === 'id');
  expect(idFrame, `no conversation id in: ${text}`).toBeTruthy();
  const answer = answerText(frames);
  expect(answer.length).toBeGreaterThan(0);
  return { conversationId: String(idFrame!.data.id), answer };
}

/** The message a chat gets when its agent no longer lets the caller in. */
const AGENT_UNAVAILABLE = "This agent isn't available to you.";

/**
 * A `/stream` turn refused because the agent doesn't let the caller in: a 403
 * with the `agent_unavailable` code and its message, the same whether the
 * agent exists or not.
 */
async function expectRefused(who: Person, body: Record<string, unknown>): Promise<void> {
  const res = await who.api.post('/stream', {
    data: { save_conversation: true, visibility: 'listed', ...body },
  });
  const text = await res.text();
  expect(res.status(), text).toBe(403);
  const errors = parseSseFrames(text).filter((f) => f.data?.type === 'error');
  expect(errors, text).toHaveLength(1);
  expect(errors[0].data.code).toBe('agent_unavailable');
  expect(String(errors[0].data.error)).toContain(AGENT_UNAVAILABLE);
}

async function conversations(agentId: string): Promise<ConversationRow[]> {
  const { rows } = await pg.query<ConversationRow>(
    `SELECT c.id::text AS id, c.user_id, c.is_shared_usage, c.shared_token,
            c.team_id::text AS team_id,
            count(m.id)::int AS messages,
            count(m.id) FILTER (WHERE coalesce(m.response, '') <> '')::int AS answered
       FROM conversations c
       LEFT JOIN conversation_messages m ON m.conversation_id = c.id
      WHERE c.agent_id = CAST($1 AS uuid)
      GROUP BY c.id`,
    [agentId],
  );
  return rows;
}

/**
 * Every answering-call usage row for the agent. The mock model answers a turn
 * in one call, so each turn writes exactly one row under its own request id:
 * the count is the number of turns and a duplicate charge shows as an extra row.
 */
async function billedTurns(agentId: string): Promise<UsageRow[]> {
  const { rows } = await pg.query<UsageRow>(
    `SELECT user_id, team_id::text AS team_id, run_kind, request_id
       FROM token_usage
      WHERE agent_id = CAST($1 AS uuid) AND source = 'agent_stream'
      ORDER BY id`,
    [agentId],
  );
  const requests = new Set(rows.map((r) => r.request_id));
  expect(requests.size, 'each usage row is its own turn').toBe(rows.length);
  return rows;
}

/** Each listed chat saved its turns, answered, with no copy of the link. */
function expectSaved(rows: ConversationRow[], ids: string[], turnsEach = 1): void {
  for (const id of ids) {
    const row = rows.find((r) => r.id === id);
    expect(row, `conversation ${id} was not saved`).toBeTruthy();
    expect(row!.messages).toBe(turnsEach);
    expect(row!.answered).toBe(turnsEach);
    expect(row!.shared_token).toBeNull();
  }
}

async function singleConversation(who: Person, id: string): Promise<Record<string, unknown>> {
  const res = await who.api.get(`/api/get_single_conversation?id=${id}`);
  expect(res.status(), await res.text()).toBe(200);
  return (await res.json()) as Record<string, unknown>;
}

async function listed(who: Person, id: string): Promise<Record<string, unknown>> {
  const res = await who.api.get('/api/get_conversations?limit=100');
  expect(res.status(), await res.text()).toBe(200);
  const items = (await res.json()) as Array<Record<string, unknown>>;
  const item = items.find((c) => c.id === id);
  expect(item, `conversation ${id} missing from the list`).toBeTruthy();
  return item!;
}

async function searched(who: Person, q: string, id: string): Promise<Record<string, unknown>> {
  const res = await who.api.get(`/api/search_conversations?q=${encodeURIComponent(q)}`);
  expect(res.status(), await res.text()).toBe(200);
  const items = (await res.json()) as Array<Record<string, unknown>>;
  const item = items.find((c) => c.id === id);
  expect(item, `conversation ${id} missing from the search`).toBeTruthy();
  return item!;
}

/** The link token each conversation endpoint hands `who` for chat `id`. */
async function linkSeenBy(who: Person, id: string, q: string): Promise<unknown[]> {
  return [
    (await singleConversation(who, id)).shared_token ?? null,
    (await listed(who, id)).shared_token ?? null,
    (await searched(who, q, id)).shared_token ?? null,
  ];
}

test.describe('tier-a · chats on an agent with a public link', () => {
  test.beforeEach(async () => {
    await resetDb();
  });

  test.afterEach(async () => {
    while (opened.length) await opened.pop()!.dispose();
  });

  test('a team admin starts several chats on a published team agent and each one is saved', async () => {
    const admin = await person('admin');
    const teamId = await createTeam(admin);
    const teamAdmin = await inWorkspace(admin, teamId);
    const agent = await createAgent(teamAdmin, 'Team helper');
    const token = await setLink(teamAdmin, agent.id, true);
    expect(token).toBeTruthy();

    const ids: string[] = [];
    for (let i = 0; i < 3; i += 1) {
      ids.push((await chat(teamAdmin, { question: `admin question ${i}`, agent_id: agent.id })).conversationId);
    }
    expect(new Set(ids).size).toBe(3);

    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(3);
    expectSaved(rows, ids);
    for (const row of rows) {
      // The admin chats as themselves in the team, not as the agent's owner.
      expect(row.user_id).toBe(admin.sub);
      expect(row.is_shared_usage).toBe(true);
      expect(row.team_id).toBe(teamId);
    }

    // Each turn bills its chatter once, in the team, as a chat.
    const billed = await billedTurns(agent.id);
    expect(billed).toHaveLength(3);
    for (const row of billed) {
      expect(row).toMatchObject({ user_id: admin.sub, team_id: teamId, run_kind: 'chat' });
    }
  });

  test('every team role starts chats on the published team agent, interleaved, and all are saved', async () => {
    const admin = await person('admin');
    const editor = await person('editor');
    const viewer = await person('viewer');
    const teamId = await createTeam(admin);
    await addMember(admin, teamId, editor, 'editor');
    await addMember(admin, teamId, viewer, 'viewer');
    const members = [
      await inWorkspace(admin, teamId),
      await inWorkspace(editor, teamId),
      await inWorkspace(viewer, teamId),
    ];
    const agent = await createAgent(members[0], 'Team helper');
    await setLink(members[0], agent.id, true);

    const byMember = new Map<string, string[]>();
    for (let round = 0; round < 2; round += 1) {
      for (const member of members) {
        const { conversationId } = await chat(member, {
          question: `round ${round} from ${member.sub}`,
          agent_id: agent.id,
        });
        byMember.set(member.sub, [...(byMember.get(member.sub) ?? []), conversationId]);
      }
    }

    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(6);
    for (const [sub, ids] of byMember) {
      expectSaved(rows, ids);
      for (const id of ids) {
        expect(rows.find((r) => r.id === id)!.user_id).toBe(sub);
      }
    }
    const billed = await billedTurns(agent.id);
    expect(billed).toHaveLength(6);
    for (const member of members) {
      const own = billed.filter((b) => b.user_id === member.sub);
      expect(own).toHaveLength(2);
      for (const row of own) expect(row).toMatchObject({ team_id: teamId, run_kind: 'chat' });
    }
  });

  test('follow-up turns in each chat are saved too', async () => {
    const admin = await person('admin');
    const viewer = await person('viewer');
    const teamId = await createTeam(admin);
    await addMember(admin, teamId, viewer, 'viewer');
    const teamAdmin = await inWorkspace(admin, teamId);
    const teamViewer = await inWorkspace(viewer, teamId);
    const agent = await createAgent(teamAdmin, 'Team helper');
    await setLink(teamAdmin, agent.id, true);

    const first = await chat(teamAdmin, { question: 'first chat', agent_id: agent.id });
    const second = await chat(teamViewer, { question: 'second chat', agent_id: agent.id });
    for (const [who, turn] of [[teamAdmin, first], [teamViewer, second]] as const) {
      const next = await chat(who, {
        question: 'and a follow-up',
        agent_id: agent.id,
        conversation_id: turn.conversationId,
      });
      expect(next.conversationId).toBe(turn.conversationId);
    }

    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(2);
    expectSaved(rows, [first.conversationId, second.conversationId], 2);
    expect(await billedTurns(agent.id)).toHaveLength(4);
  });

  test('link users and the owner each start several chats on a published personal agent', async () => {
    const owner = await person('owner');
    const visitorA = await person('visitor-a');
    const visitorB = await person('visitor-b');
    const agent = await createAgent(owner, 'Public helper');
    const token = (await setLink(owner, agent.id, true))!;
    await openLink(visitorA, token);
    await openLink(visitorB, token);

    const ids = new Map<string, string[]>();
    for (let round = 0; round < 2; round += 1) {
      for (const who of [visitorA, visitorB, owner]) {
        const { conversationId } = await chat(who, { question: `round ${round}`, agent_id: agent.id });
        ids.set(who.sub, [...(ids.get(who.sub) ?? []), conversationId]);
      }
    }

    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(6);
    for (const [sub, own] of ids) {
      expectSaved(rows, own);
      for (const id of own) {
        const row = rows.find((r) => r.id === id)!;
        expect(row.user_id).toBe(sub);
        // Only the owner's own chats are not shared usage.
        expect(row.is_shared_usage).toBe(sub !== owner.sub);
        expect(row.team_id).toBeNull();
      }
    }

    // A signed-in visitor pays for their own chat, in their Personal workspace.
    const billed = await billedTurns(agent.id);
    expect(billed).toHaveLength(6);
    for (const who of [visitorA, visitorB, owner]) {
      const own = billed.filter((b) => b.user_id === who.sub);
      expect(own).toHaveLength(2);
      for (const row of own) expect(row).toMatchObject({ team_id: null, run_kind: 'chat' });
    }
  });

  test('a caller who sends the link token without opening the link page needs it on every turn, and a new link cuts it off', async () => {
    const owner = await person('owner');
    const client = await person('client');
    const agent = await createAgent(owner, 'Public helper');
    const token = (await setLink(owner, agent.id, true))!;

    // Two new chats and a follow-up, each authorized by the token it carries.
    const first = await chat(client, { question: 'zebra first', agent_id: agent.id, shared_token: token });
    const second = await chat(client, { question: 'zebra second', agent_id: agent.id, shared_token: token });
    await chat(client, {
      question: 'more',
      agent_id: agent.id,
      conversation_id: first.conversationId,
      shared_token: token,
    });

    // Sending the token gave the caller nothing lasting: without it they are
    // refused, and the conversation API does not show them the link.
    await expectRefused(client, { question: 'no token', agent_id: agent.id, conversation_id: first.conversationId });
    expect(await linkSeenBy(client, first.conversationId, 'zebra first')).toEqual([null, null, null]);

    // A new link cuts the old token off.
    await setLink(owner, agent.id, false);
    const fresh = (await setLink(owner, agent.id, true))!;
    await expectRefused(client, { question: 'old token', agent_id: agent.id, shared_token: token });
    await chat(client, { question: 'zebra fresh', agent_id: agent.id, shared_token: fresh });

    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(3);
    expectSaved(rows, [second.conversationId]);
    expectSaved(rows, [first.conversationId], 2);
    const billed = await billedTurns(agent.id);
    expect(billed).toHaveLength(4);
    for (const row of billed) {
      expect(row).toMatchObject({ user_id: client.sub, team_id: null, run_kind: 'chat' });
    }
  });

  test("a link user's chat saved with a copy of the link reopens on it while the link is unchanged", async () => {
    const owner = await person('owner');
    const visitor = await person('visitor');
    const agent = await createAgent(owner, 'Public helper');
    const token = (await setLink(owner, agent.id, true))!;
    await openLink(visitor, token);
    const older = await chat(visitor, { question: 'zebra older', agent_id: agent.id });
    const newer = await chat(visitor, { question: 'zebra newer', agent_id: agent.id });
    // A chat saved before this fix kept a copy of the link.
    await pg.query('UPDATE conversations SET shared_token = $1 WHERE id = CAST($2 AS uuid)', [
      token,
      older.conversationId,
    ]);

    // The visitor drops the agent from their shared agents.
    const removed = await visitor.api.delete(`/api/remove_shared_agent?id=${agent.id}`);
    expect(removed.status(), await removed.text()).toBe(200);
    await expectRefused(visitor, { question: 'no token', agent_id: agent.id, conversation_id: newer.conversationId });

    // The older chat still shows its link, so the app reopens it on the link page.
    expect(await linkSeenBy(visitor, older.conversationId, 'zebra older')).toEqual([token, token, token]);
    expect(await linkSeenBy(visitor, newer.conversationId, 'zebra newer')).toEqual([null, null, null]);
    await chat(visitor, {
      question: 'more',
      agent_id: agent.id,
      conversation_id: older.conversationId,
      shared_token: token,
    });

    // A new link ends it.
    await setLink(owner, agent.id, false);
    await setLink(owner, agent.id, true);
    expect(await linkSeenBy(visitor, older.conversationId, 'zebra older')).toEqual([null, null, null]);
  });

  test('a personal agent shared with a team and published: members start several chats', async () => {
    const owner = await person('owner');
    const lead = await person('lead');
    const member = await person('member');
    const teamId = await createTeam(lead);
    await addMember(lead, teamId, member, 'viewer');
    await addMember(lead, teamId, owner, 'viewer');
    const agent = await createAgent(owner, 'Shared helper');
    await setLink(owner, agent.id, true);
    const grant = await owner.api.post(`/api/teams/${teamId}/grants`, {
      data: { resource_type: 'agent', resource_id: agent.id, access_level: 'viewer' },
    });
    expect(grant.status(), await grant.text()).toBeLessThan(300);

    // A personal agent shared with a team is chatted in the member's Personal workspace.
    const ids: string[] = [];
    for (const who of [member, lead, member, lead]) {
      ids.push((await chat(who, { question: 'how do I start?', agent_id: agent.id })).conversationId);
    }

    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(4);
    expectSaved(rows, ids);
    for (const row of rows) {
      expect(row.is_shared_usage).toBe(true);
      expect(row.team_id).toBeNull();
    }
    const billed = await billedTurns(agent.id);
    expect(billed).toHaveLength(4);
    for (const who of [member, lead]) {
      const own = billed.filter((b) => b.user_id === who.sub);
      expect(own).toHaveLength(2);
      for (const row of own) expect(row).toMatchObject({ team_id: null, run_kind: 'chat' });
    }
  });

  test('API-key traffic on a published team agent keeps saving and billing its publisher', async () => {
    const admin = await person('admin');
    const teamId = await createTeam(admin);
    const teamAdmin = await inWorkspace(admin, teamId);
    const agent = await createAgent(teamAdmin, 'Team helper');
    await setLink(teamAdmin, agent.id, true);
    // A member's chat first, so the link has been used by someone.
    await chat(teamAdmin, { question: 'member chat', agent_id: agent.id });

    const keyApi = await playwright.request.newContext({ baseURL: API_URL });
    opened.push(keyApi);
    const ids: string[] = [];
    for (let i = 0; i < 2; i += 1) {
      const res = await keyApi.post('/stream', { data: { question: `widget ${i}`, api_key: agent.key } });
      const text = await res.text();
      expect(res.status(), text).toBe(200);
      const frames = parseSseFrames(text);
      expect(frames.filter((f) => f.data?.type === 'error'), text).toEqual([]);
      ids.push(String(frames.find((f) => f.data?.type === 'id')!.data.id));
    }

    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(3);
    expectSaved(rows, ids);
    const { rows: payer } = await pg.query<{ access_payer_id: string | null }>(
      'SELECT access_payer_id FROM agents WHERE id = CAST($1 AS uuid)',
      [agent.id],
    );
    const billed = await billedTurns(agent.id);
    expect(billed).toHaveLength(3);
    const published = billed.filter((b) => b.run_kind === 'published');
    expect(published).toHaveLength(2);
    for (const row of published) {
      expect(row.user_id).toBe(payer[0].access_payer_id);
      expect(row.team_id).toBe(teamId);
    }
  });

  test('the conversation API shows an agent link only to people who may see it', async () => {
    const admin = await person('admin');
    const viewer = await person('viewer');
    const visitor = await person('visitor');
    const teamId = await createTeam(admin);
    await addMember(admin, teamId, viewer, 'viewer');
    const teamAdmin = await inWorkspace(admin, teamId);
    const teamViewer = await inWorkspace(viewer, teamId);
    const agent = await createAgent(teamAdmin, 'Team helper');
    const token = (await setLink(teamAdmin, agent.id, true))!;
    await openLink(visitor, token);

    const adminChat = await chat(teamAdmin, { question: 'zebra admin', agent_id: agent.id });
    const viewerChat = await chat(teamViewer, { question: 'zebra viewer', agent_id: agent.id });
    const visitorChat = await chat(visitor, { question: 'zebra visitor', agent_id: agent.id });

    // The admin manages the link; the visitor opened it; a viewer may not see it.
    expect(await linkSeenBy(teamAdmin, adminChat.conversationId, 'zebra admin')).toEqual([token, token, token]);
    expect(await linkSeenBy(visitor, visitorChat.conversationId, 'zebra visitor')).toEqual([token, token, token]);
    expect(await linkSeenBy(teamViewer, viewerChat.conversationId, 'zebra viewer')).toEqual([null, null, null]);

    // A chat saved before this fix with a copy of the link does not leak it.
    await pg.query('UPDATE conversations SET shared_token = $1 WHERE id = CAST($2 AS uuid)', [
      token,
      viewerChat.conversationId,
    ]);
    expect(await linkSeenBy(teamViewer, viewerChat.conversationId, 'zebra viewer')).toEqual([null, null, null]);
    await pg.query('UPDATE conversations SET shared_token = NULL WHERE id = CAST($1 AS uuid)', [
      viewerChat.conversationId,
    ]);

    // A new link replaces the old one in every chat; turning it off clears it.
    await setLink(teamAdmin, agent.id, false);
    expect(await linkSeenBy(teamAdmin, adminChat.conversationId, 'zebra admin')).toEqual([null, null, null]);
    expect(await linkSeenBy(visitor, visitorChat.conversationId, 'zebra visitor')).toEqual([null, null, null]);
    const fresh = (await setLink(teamAdmin, agent.id, true))!;
    expect(fresh).not.toBe(token);
    expect(await linkSeenBy(teamAdmin, adminChat.conversationId, 'zebra admin')).toEqual([fresh, fresh, fresh]);

    // Nobody reads someone else's chat through these endpoints.
    const res = await visitor.api.get(`/api/get_single_conversation?id=${adminChat.conversationId}`);
    expect(res.status()).toBe(404);
  });

  test('an agent without a link: members still start several chats', async () => {
    const admin = await person('admin');
    const viewer = await person('viewer');
    const teamId = await createTeam(admin);
    await addMember(admin, teamId, viewer, 'viewer');
    const teamAdmin = await inWorkspace(admin, teamId);
    const teamViewer = await inWorkspace(viewer, teamId);
    const agent = await createAgent(teamAdmin, 'Team helper');

    const ids: string[] = [];
    for (const who of [teamAdmin, teamViewer, teamAdmin, teamViewer]) {
      ids.push((await chat(who, { question: 'hello', agent_id: agent.id })).conversationId);
    }
    const rows = await conversations(agent.id);
    expect(rows).toHaveLength(4);
    expectSaved(rows, ids);
    expect(await linkSeenBy(teamAdmin, ids[0], 'hello')).toEqual([null, null, null]);
  });

  test('someone outside the team with only the agent id is refused and nothing is billed', async () => {
    const admin = await person('admin');
    const stranger = await person('stranger');
    const teamId = await createTeam(admin);
    const teamAdmin = await inWorkspace(admin, teamId);
    const agent = await createAgent(teamAdmin, 'Team helper');
    await setLink(teamAdmin, agent.id, true);
    await chat(teamAdmin, { question: 'member chat', agent_id: agent.id });

    await expectRefused(stranger, { question: 'let me in', agent_id: agent.id });
    const rows = await conversations(agent.id);
    expect(rows.filter((r) => r.user_id === stranger.sub)).toEqual([]);
    expect((await billedTurns(agent.id)).filter((b) => b.user_id === stranger.sub)).toEqual([]);
  });

  test('in the app, a link user starts another chat on the agent page and the sidebar reopens each on that page', async ({
    browser,
  }) => {
    const owner = await person('owner');
    const agent = await createAgent(owner, 'Public helper');
    const token = (await setLink(owner, agent.id, true))!;

    const { context, sub, token: jwt } = await newUserContext(browser);
    const visitorApi = await playwright.request.newContext({
      baseURL: API_URL,
      extraHTTPHeaders: { Authorization: `Bearer ${jwt}` },
    });
    opened.push(visitorApi);
    const visitor: Person = { sub, api: visitorApi };
    try {
      await openLink(visitor, token);
      // An earlier chat with the agent, so the one started in the app is not the first.
      const earlier = await chat(visitor, { question: 'an earlier chat', agent_id: agent.id });

      const page = await context.newPage();
      await page.goto(`/agents/shared/${token}`);
      const textarea = page.locator('#message-input');
      await expect(textarea).toBeVisible();
      await textarea.fill('a new chat from the agent page');
      const streamDone = page.waitForResponse(
        (r) => r.url().includes('/stream') && r.request().method() === 'POST',
        { timeout: 45_000 },
      );
      await textarea.press('Enter');
      const streamRes = await streamDone;
      expect(streamRes.status()).toBe(200);
      const frames = parseSseFrames(await streamRes.text());
      expect(frames.filter((f) => f.data?.type === 'error')).toEqual([]);
      const created = String(frames.find((f) => f.data?.type === 'id')?.data.id);

      const rows = await conversations(agent.id);
      expect(rows).toHaveLength(2);
      expectSaved(rows, [earlier.conversationId, created]);

      // Both chats are in the sidebar; each opens back on the agent's page.
      await page.goto('/c/new');
      for (const id of [earlier.conversationId, created]) {
        await conversationLink(page, id).click();
        await expect(page).toHaveURL(new RegExp(`/agents/shared/${token}$`));
        await page.goto('/c/new');
      }
    } finally {
      await context.close();
    }
  });

  test('in the app, a follow-up after the link is turned off says the agent is unavailable', async ({ browser }) => {
    const owner = await person('owner');
    const agent = await createAgent(owner, 'Public helper');
    const token = (await setLink(owner, agent.id, true))!;

    const { context, sub, token: jwt } = await newUserContext(browser);
    const visitorApi = await playwright.request.newContext({
      baseURL: API_URL,
      extraHTTPHeaders: { Authorization: `Bearer ${jwt}` },
    });
    opened.push(visitorApi);
    const visitor: Person = { sub, api: visitorApi };
    try {
      await openLink(visitor, token);
      const earlier = await chat(visitor, { question: 'before the link went', agent_id: agent.id });
      await setLink(owner, agent.id, false);

      // Over the API, with the agent named or not.
      await expectRefused(visitor, { question: 'api follow-up', agent_id: agent.id, conversation_id: earlier.conversationId });
      await expectRefused(visitor, { question: 'api follow-up', conversation_id: earlier.conversationId });

      // In the app: the chat still opens, and a follow-up says why it can't go on.
      const page = await context.newPage();
      await page.goto('/c/new');
      await conversationLink(page, earlier.conversationId).click();
      // Type only once the chat has loaded, or the load clears the input.
      await expect(page.getByText('before the link went')).toBeVisible();
      const textarea = page.locator('#message-input');
      await expect(textarea).toBeVisible();
      await textarea.fill('app follow-up');
      const streamDone = page.waitForResponse(
        (r) => r.url().includes('/stream') && r.request().method() === 'POST',
        { timeout: 45_000 },
      );
      await textarea.press('Enter');
      expect((await streamDone).status()).toBe(403);
      await expect(page.getByText(AGENT_UNAVAILABLE)).toBeVisible();
      await expect(page.getByText('Unknown error occurred')).toHaveCount(0);

      const rows = await conversations(agent.id);
      expectSaved(rows, [earlier.conversationId]);
      expect((await billedTurns(agent.id)).length).toBe(1);
    } finally {
      await context.close();
    }
  });

  test('in the app, a team viewer reopens a chat on the agent page of a published team agent without seeing its link and carries on', async ({
    browser,
  }) => {
    const admin = await person('admin');
    const teamId = await createTeam(admin);
    const teamAdmin = await inWorkspace(admin, teamId);
    const agent = await createAgent(teamAdmin, 'Team helper');
    const token = (await setLink(teamAdmin, agent.id, true))!;
    await chat(teamAdmin, { question: 'the admin chats first', agent_id: agent.id });

    const { context, sub, token: jwt } = await newUserContext(browser);
    await pg.query('INSERT INTO users (user_id) VALUES ($1) ON CONFLICT DO NOTHING', [sub]);
    const teamViewer: Person = {
      sub,
      api: await playwright.request.newContext({
        baseURL: API_URL,
        extraHTTPHeaders: { Authorization: `Bearer ${jwt}`, 'X-DocsGPT-Workspace': teamId },
      }),
    };
    opened.push(teamViewer.api);
    await addMember(admin, teamId, teamViewer, 'viewer');
    // The app opens in the team workspace.
    await context.addInitScript(
      ([key, team]) => window.localStorage.setItem(key, team),
      [`DocsGPTWorkspace:${sub}`, teamId],
    );
    try {
      const own = await chat(teamViewer, { question: 'the viewer chats next', agent_id: agent.id });

      const page = await context.newPage();
      await page.goto('/c/new');
      await conversationLink(page, own.conversationId).click();
      // The agent's chat page, with the agent, never its link.
      await expect(page).toHaveURL(new RegExp(`/agents/${agent.id}/c/${own.conversationId}$`));
      expect(page.url()).not.toContain(token);

      const textarea = page.locator('#message-input');
      await expect(textarea).toBeVisible();
      await textarea.fill('a follow-up from the app');
      const streamDone = page.waitForResponse(
        (r) => r.url().includes('/stream') && r.request().method() === 'POST',
        { timeout: 45_000 },
      );
      await textarea.press('Enter');
      const streamRes = await streamDone;
      expect(streamRes.status()).toBe(200);
      const frames = parseSseFrames(await streamRes.text());
      expect(frames.filter((f) => f.data?.type === 'error')).toEqual([]);

      const rows = await conversations(agent.id);
      expect(rows).toHaveLength(2);
      expectSaved(rows, [own.conversationId], 2);
      const billed = (await billedTurns(agent.id)).filter((b) => b.user_id === sub);
      expect(billed).toHaveLength(2);
      for (const row of billed) expect(row).toMatchObject({ team_id: teamId, run_kind: 'chat' });
    } finally {
      await context.close();
    }
  });
});
