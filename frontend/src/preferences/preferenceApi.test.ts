import conversationService from '../api/services/conversationService';
import userService from '../api/services/userService';
import {
  fetchPromptList,
  getConversations,
  getDocsWithPagination,
  getPrompts,
  latestPromptList,
} from './preferenceApi';

vi.mock('../api/services/conversationService', () => ({
  default: { getConversations: vi.fn() },
}));
vi.mock('../api/services/userService', () => ({
  default: { getDocsWithPagination: vi.fn(), getPrompts: vi.fn() },
}));

const listing = (rows: unknown[]) =>
  vi
    .mocked(conversationService.getConversations)
    .mockResolvedValue({ ok: true, json: async () => rows } as Response);

describe('getConversations', () => {
  it("keeps each chat's unread mark from the server", async () => {
    listing([
      { id: 'c1', name: 'One', agent_id: null, date: 'd1', unread: true },
      { id: 'c2', name: 'Two', agent_id: null, date: 'd2', unread: false },
    ]);
    const { data } = await getConversations('tok');
    expect(data?.map((chat) => chat.unread)).toEqual([true, false]);
  });

  it('leaves the mark out when the server sends none', async () => {
    listing([{ id: 'c1', name: 'One', agent_id: null, date: 'd1' }]);
    const { data } = await getConversations('tok');
    expect(data?.[0]).not.toHaveProperty('unread');
  });

  it('stamps when the request went out, for marks changed while it ran', async () => {
    listing([]);
    const before = Date.now();
    const result = await getConversations('tok');
    expect(result.requestedAt).toBeGreaterThanOrEqual(before);
    expect(result.requestedAt).toBeLessThanOrEqual(Date.now());
  });
});

describe('getDocsWithPagination', () => {
  const listed = () => {
    vi.mocked(userService.getDocsWithPagination).mockResolvedValue({
      ok: true,
      json: async () => ({ paginated: [], total: 0, subtree_total: 7 }),
    } as Response);
    return vi.mocked(userService.getDocsWithPagination);
  };

  it('scopes the listing to a folder, its own sources or its subtree', async () => {
    const service = listed();
    const page = await getDocsWithPagination('date', 'desc', 1, 12, '', null, {
      scope: { folder: 'f-1', direct: true },
    });
    expect(service.mock.lastCall![0]).toContain('&folder=f-1&direct=true');
    expect(page?.subtreeTotal).toBe(7);
    await getDocsWithPagination('date', 'desc', 1, 12, 'a&b', null, {
      scope: { folder: 'root', direct: false },
    });
    expect(service.mock.lastCall![0]).toContain(
      'search=a%26b&folder=root&direct=false',
    );
  });

  it('sends no folder without a scope', async () => {
    const service = listed();
    await getDocsWithPagination('date', 'desc', 1, 12, '', null);
    expect(service.mock.lastCall![0]).not.toContain('folder=');
  });
});

describe('fetchPromptList', () => {
  type Reply = { ok: boolean; status: number; json: () => Promise<unknown> };
  const replies: ((reply: Reply) => void)[] = [];
  const answer = (index: number, list: unknown, ok = true) =>
    replies[index]({
      ok,
      status: ok ? 200 : 500,
      json: () => Promise.resolve(list),
    });
  const a = [{ id: 'a', name: 'Older', type: 'private' }];
  const b = [{ id: 'b', name: 'Newer', type: 'private' }];

  beforeEach(() => {
    replies.length = 0;
    vi.mocked(userService.getPrompts).mockImplementation(
      () => new Promise((resolve) => replies.push(resolve)),
    );
  });

  // A save's reload and the start load both out: the later request read
  // the list after the change, so its answer wins whatever lands last.
  it('answers an older request with a newer one that answered first', async () => {
    const older = fetchPromptList('tok');
    const newer = fetchPromptList('tok');
    answer(1, b);
    expect(await newer).toEqual(b);
    answer(0, a);
    expect(await older).toEqual(b);
  });

  it('keeps an older answer that lands first, until the newer one does', async () => {
    const older = fetchPromptList('tok');
    const newer = fetchPromptList('tok');
    answer(0, a);
    expect(await older).toEqual(a);
    answer(1, b);
    expect(await newer).toEqual(b);
  });

  it('fails only when no newer request has answered', async () => {
    const older = fetchPromptList('tok');
    const newer = fetchPromptList('tok');
    answer(1, b);
    await newer;
    answer(0, null, false);
    expect(await older).toEqual(b);
    const alone = fetchPromptList('tok');
    answer(2, null, false);
    await expect(alone).rejects.toThrow();
  });

  // Both answer before either list is written: the older one's write comes
  // second, so it writes the newer list.
  it('writes the newer list for an older one a later load overtook', async () => {
    const older = fetchPromptList('tok');
    const newer = fetchPromptList('tok');
    answer(0, a);
    const olderList = await older;
    expect(latestPromptList(olderList)).toBe(olderList);
    answer(1, b);
    const newerList = await newer;
    expect(latestPromptList(newerList)).toEqual(b);
    expect(latestPromptList(olderList)).toEqual(b);
  });

  it('keeps the empty list of a failure until a later load answers', async () => {
    const logged = vi
      .spyOn(console, 'error')
      .mockImplementation(() => undefined);
    const failed = getPrompts('tok');
    const later = getPrompts('tok');
    answer(0, null, false);
    const empty = await failed;
    expect(empty).toEqual([]);
    expect(latestPromptList(empty)).toBe(empty);
    answer(1, b);
    await later;
    expect(latestPromptList(empty)).toEqual(b);
    logged.mockRestore();
  });
});
