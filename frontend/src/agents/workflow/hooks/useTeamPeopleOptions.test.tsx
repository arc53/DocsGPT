import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: Record<string, unknown>) =>
      options ? `${key}:${JSON.stringify(options)}` : key,
  }),
}));
vi.mock('react-redux', () => ({ useSelector: () => null }));
const listMembers = vi.hoisted(() => vi.fn());
vi.mock('../../../api/services/teamsService', () => ({
  default: { listMembers },
}));

import { truncateSub } from '../../../utils/personLabel';
import { type TeamPeople, useTeamPeopleOptions } from './useTeamPeopleOptions';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const LEFT = 'a1b2c3d4-0000-4000-8000-00000000beef';

describe('useTeamPeopleOptions', () => {
  let container: HTMLDivElement;
  let root: Root;
  let people: TeamPeople;

  function Probe({
    selected,
    teamId = 'team_1',
  }: {
    selected: string[];
    teamId?: string | null;
  }) {
    people = useTeamPeopleOptions(teamId, selected);
    return null;
  }

  beforeEach(() => {
    container = document.createElement('div');
    root = createRoot(container);
    listMembers.mockReset();
  });

  afterEach(() => {
    act(() => root.unmount());
  });

  const render = async (selected: string[], teamId?: string | null) => {
    await act(async () => {
      root.render(<Probe selected={selected} teamId={teamId} />);
    });
  };

  it('marks a picked person who is no longer in the team', async () => {
    listMembers.mockResolvedValue({
      members: [{ user_id: 'u1', email: 'lena@example.com' }],
    });
    await render(['u1', LEFT]);
    expect(people.status).toBe('ready');
    expect(people.options.map((o) => o.value)).toEqual(['u1', LEFT]);
    expect(people.options[1].label).toBe(
      `agents.workflow.askPerson.who.personLeft:${JSON.stringify({
        id: truncateSub(LEFT),
        interpolation: { escapeValue: false },
      })}`,
    );
  });

  it('says a failed load is an error, keeps the picks by id, and loads again on retry', async () => {
    listMembers.mockRejectedValueOnce(new Error('offline'));
    await render([LEFT]);
    expect(people.status).toBe('error');
    expect(people.options).toEqual([{ value: LEFT, label: truncateSub(LEFT) }]);

    let answer: (value: unknown) => void = () => undefined;
    listMembers.mockReturnValueOnce(new Promise((r) => (answer = r)));
    await act(async () => people.retry());
    expect(people.status).toBe('loading');
    await act(async () =>
      answer({ members: [{ user_id: 'u1', email: 'lena@example.com' }] }),
    );
    expect(listMembers).toHaveBeenCalledTimes(2);
    expect(people.status).toBe('ready');
    expect(people.options.map((o) => o.value)).toEqual(['u1', LEFT]);
  });

  it("forgets the last team's members while another team's load", async () => {
    listMembers.mockResolvedValueOnce({
      members: [{ user_id: 'u1', email: 'lena@example.com' }],
    });
    await render([], 'team_1');
    expect(people.options.map((o) => o.value)).toEqual(['u1']);

    listMembers.mockReturnValueOnce(new Promise(() => undefined));
    await render([], 'team_2');
    expect(listMembers).toHaveBeenLastCalledWith('team_2', null);
    expect(people.status).toBe('loading');
    expect(people.options).toEqual([]);
  });
});
