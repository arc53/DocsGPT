import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-redux', () => ({
  useSelector: () => 'token',
}));

const service = vi.hoisted(() => ({ getDiscoveredTopics: vi.fn() }));
vi.mock('../../api/services/userService', () => ({ default: service }));

import { useDiscoveredTopics } from './useDiscoveredTopics';

function body(name: string) {
  return {
    ok: true,
    json: async () => ({
      success: true,
      reason: null,
      topics: [{ id: name, name }],
      owner_topics: {},
    }),
  };
}

let seen: ReturnType<typeof useDiscoveredTopics>[] = [];
function Probe({
  agentId,
  refreshKey,
}: {
  agentId?: string;
  refreshKey?: string;
}) {
  seen.push(useDiscoveredTopics(agentId, refreshKey));
  return null;
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  seen = [];
  container = document.createElement('div');
  root = createRoot(container);
  service.getDiscoveredTopics.mockReset();
});

afterEach(() => act(() => root.unmount()));

const last = () => seen[seen.length - 1];

describe('useDiscoveredTopics', () => {
  it('asks nothing without an agent', () => {
    act(() => root.render(<Probe />));
    expect(last().status).toBe('idle');
    expect(service.getDiscoveredTopics).not.toHaveBeenCalled();
  });

  it('keeps a confirmed promotion if refreshing the same agent fails', async () => {
    service.getDiscoveredTopics
      .mockResolvedValueOnce(body('A'))
      .mockRejectedValueOnce(new Error('offline'));
    await act(async () => root.render(<Probe agentId="a" refreshKey="1" />));
    act(() => last().markPromoted('A', 'owned'));
    await act(async () => root.render(<Probe agentId="a" refreshKey="2" />));
    expect(last().status).toBe('ready');
    expect(last().data?.topics[0].promoted_topic_id).toBe('owned');
  });

  it('ignores an older response still pending when the promotion succeeds', async () => {
    const previous = Promise.withResolvers<ReturnType<typeof body>>();
    service.getDiscoveredTopics
      .mockResolvedValueOnce(body('A'))
      .mockReturnValueOnce(previous.promise);
    await act(async () => root.render(<Probe agentId="a" />));
    act(() => root.render(<Probe agentId="a" refreshKey="1" />));
    act(() => last().markPromoted('A', 'owned'));
    await act(async () => previous.resolve(body('A')));
    expect(last().status).toBe('ready');
    expect(last().data?.topics[0].promoted_topic_id).toBe('owned');
  });

  it('does not keep private data when the server denies a refresh', async () => {
    service.getDiscoveredTopics
      .mockResolvedValueOnce(body('A'))
      .mockResolvedValueOnce({ ok: false, status: 403 });
    await act(async () => root.render(<Probe agentId="a" />));
    await act(async () => root.render(<Probe agentId="a" refreshKey="1" />));
    expect(last().status).toBe('error');
    expect(last().data).toBeNull();
  });

  it('drops another agent’s rows at once, and keeps its own while refreshing', async () => {
    service.getDiscoveredTopics.mockResolvedValueOnce(body('A'));
    await act(async () => root.render(<Probe agentId="a" refreshKey="1" />));
    expect(last().data?.topics[0].name).toBe('A');

    let resolve: (value: unknown) => void = () => undefined;
    service.getDiscoveredTopics.mockReturnValueOnce(
      new Promise((r) => (resolve = r)),
    );
    act(() => root.render(<Probe agentId="a" refreshKey="2" />));
    expect(last().status).toBe('loading');
    expect(last().data?.topics[0].name).toBe('A');
    await act(async () => resolve(body('A2')));

    service.getDiscoveredTopics.mockReturnValueOnce(
      new Promise(() => undefined),
    );
    act(() => root.render(<Probe agentId="b" refreshKey="2" />));
    expect(last().status).toBe('loading');
    expect(last().data).toBeNull();
  });
});
