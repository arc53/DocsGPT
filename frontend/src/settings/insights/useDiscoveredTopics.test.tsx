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
