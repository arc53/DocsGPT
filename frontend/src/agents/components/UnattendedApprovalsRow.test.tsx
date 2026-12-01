import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('react-redux', () => ({
  useSelector: () => null,
  useDispatch: () => vi.fn(),
}));
const listMembers = vi.hoisted(() => vi.fn());
vi.mock('../../api/services/teamsService', () => ({
  default: { listMembers },
}));

import {
  MAX_UNATTENDED_PEOPLE,
  normalizeUnattendedApprovals,
  offersUnattendedApprovals,
  unattendedApprovalsProblem,
} from '../unattendedApprovals';
import type { AskPersonWorkspace } from '../workflow/askPersonConfig';
import UnattendedApprovalsRow from './UnattendedApprovalsRow';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const TEAM: AskPersonWorkspace = {
  personal: false,
  teamId: 'team_1',
  teamName: 'Procurement',
};
const PERSONAL: AskPersonWorkspace = {
  personal: true,
  teamId: null,
  teamName: '',
};
const KEY = 'agents.form.advanced.unattended';

describe('normalizeUnattendedApprovals', () => {
  it('reads a missing setting as deny with the step’s defaults', () => {
    expect(normalizeUnattendedApprovals(undefined)).toEqual({
      mode: 'deny',
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '3d',
    });
  });

  it('keeps what is valid and replaces the rest', () => {
    expect(
      normalizeUnattendedApprovals({
        mode: 'ask',
        ask: { mode: 'people', people: ['u1'] },
        wait: '2w',
      }),
    ).toEqual({
      mode: 'ask',
      ask: { mode: 'people', role: 'admin', people: ['u1'] },
      wait: '3d',
    });
  });

  it('applies to agents whose run can stop and go on', () => {
    expect(offersUnattendedApprovals('classic')).toBe(true);
    expect(offersUnattendedApprovals('react')).toBe(true);
    expect(offersUnattendedApprovals('agentic')).toBe(true);
    expect(offersUnattendedApprovals('')).toBe(true);
    expect(offersUnattendedApprovals('research')).toBe(false);
    expect(offersUnattendedApprovals('workflow')).toBe(false);
  });
});

describe('unattendedApprovalsProblem', () => {
  const people = (count: number) => ({
    mode: 'ask',
    ask: {
      mode: 'people',
      people: Array.from({ length: count }, (_, i) => `u${i}`),
    },
  });

  it('Specific people must name someone, and at most 50', () => {
    expect(unattendedApprovalsProblem(people(0), 'classic', TEAM)).toBe(
      'noPeople',
    );
    expect(unattendedApprovalsProblem(people(1), 'classic', TEAM)).toBeNull();
    expect(
      unattendedApprovalsProblem(people(MAX_UNATTENDED_PEOPLE), '', TEAM),
    ).toBeNull();
    expect(
      unattendedApprovalsProblem(
        people(MAX_UNATTENDED_PEOPLE + 1),
        'classic',
        TEAM,
      ),
    ).toBe('tooManyPeople');
  });

  it('a setting the form does not show never blocks a save', () => {
    expect(unattendedApprovalsProblem(people(0), 'research', TEAM)).toBeNull();
    expect(unattendedApprovalsProblem(people(0), 'workflow', TEAM)).toBeNull();
    expect(
      unattendedApprovalsProblem(
        { ...people(0), mode: 'deny' },
        'classic',
        TEAM,
      ),
    ).toBeNull();
    expect(
      unattendedApprovalsProblem(people(0), 'classic', PERSONAL),
    ).toBeNull();
  });
});

describe('UnattendedApprovalsRow', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    listMembers.mockReset();
    listMembers.mockResolvedValue({
      members: [{ user_id: 'u2', email: 'lena@example.com', role: 'admin' }],
    });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = (value: unknown, workspace = TEAM, disabled = false) => {
    const onChange = vi.fn();
    act(() =>
      root.render(
        <UnattendedApprovalsRow
          value={value}
          workspace={workspace}
          onChange={onChange}
          disabled={disabled}
        />,
      ),
    );
    return onChange;
  };
  const radio = (mode: 'deny' | 'ask') =>
    container.querySelector<HTMLButtonElement>(`button[value="${mode}"]`)!;

  it('denies by default and shows nothing more', () => {
    render(undefined);
    expect(container.textContent).toContain(`${KEY}.title`);
    expect(container.textContent).toContain(`${KEY}.hint`);
    expect(radio('deny').getAttribute('aria-checked')).toBe('true');
    expect(container.textContent).not.toContain(`${KEY}.who.label`);
    expect(container.textContent).not.toContain(`${KEY}.wait`);
  });

  it('picking Ask in Activity turns it on with the defaults', () => {
    const onChange = render(undefined);
    act(() => radio('ask').click());
    expect(onChange).toHaveBeenLastCalledWith({
      mode: 'ask',
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '3d',
    });
  });

  it('asking opens who is asked and how long to wait', () => {
    render({ mode: 'ask', wait: '1d' });
    expect(container.textContent).toContain(`${KEY}.who.label`);
    expect(container.textContent).toContain(`${KEY}.who.starter`);
    expect(container.textContent).toContain(`${KEY}.wait`);
    expect(container.textContent).toContain(`${KEY}.waitHint`);
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.wait.1d',
    );
  });

  it('in Personal the owner is asked and there is no choice', () => {
    render({ mode: 'ask' }, PERSONAL);
    expect(container.textContent).toContain(`${KEY}.who.personal`);
    expect(container.textContent).not.toContain(`${KEY}.who.label`);
  });

  it('Specific people adds the team’s member picker', async () => {
    render({ mode: 'ask', ask: { mode: 'people', people: ['u2'] } });
    await act(async () => {});
    expect(listMembers).toHaveBeenCalledWith('team_1', null);
    expect(container.textContent).toContain('lena@example.com');
  });

  it('Specific people with nobody named says so under the picker', async () => {
    render({ mode: 'ask', ask: { mode: 'people', people: [] } });
    await act(async () => {});
    const error = container.querySelector('[role="alert"]');
    expect(error?.textContent).toBe(`${KEY}.errors.noPeople`);
    const picker = container.querySelector(
      '[data-slot="multi-select-trigger"]',
    );
    expect(picker?.getAttribute('aria-invalid')).toBe('true');
  });

  it('more people than the cap says so under the picker', async () => {
    const people = Array.from(
      { length: MAX_UNATTENDED_PEOPLE + 1 },
      (_, i) => `u${i}`,
    );
    render({ mode: 'ask', ask: { mode: 'people', people } });
    await act(async () => {});
    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      `${KEY}.errors.tooManyPeople`,
    );
  });

  it('named people show no error', async () => {
    render({ mode: 'ask', ask: { mode: 'people', people: ['u2'] } });
    await act(async () => {});
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('a read-only viewer cannot change who is named', async () => {
    render(
      { mode: 'ask', ask: { mode: 'people', people: ['u2'] } },
      TEAM,
      true,
    );
    await act(async () => {});
    const picker = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('lena@example.com'),
    )!;
    expect(picker).toBeDefined();
    expect(picker.disabled).toBe(true);
  });

  it('loads no members until Specific people is picked', () => {
    render({ mode: 'ask', ask: { mode: 'roles' } });
    expect(listMembers).not.toHaveBeenCalled();
    expect(container.textContent).toContain(`${KEY}.who.admins`);
  });
});
