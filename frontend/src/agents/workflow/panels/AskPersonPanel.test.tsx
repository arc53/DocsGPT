import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { type Node } from 'reactflow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
  Trans: ({ i18nKey }: { i18nKey: string }) => i18nKey,
}));
vi.mock('react-redux', () => ({
  useSelector: () => null,
  useDispatch: () => vi.fn(),
}));
const listMembers = vi.hoisted(() => vi.fn());
vi.mock('../../../api/services/teamsService', () => ({
  default: { listMembers },
}));

import {
  type AskPersonWorkspace,
  createDefaultAskPersonConfig,
} from '../askPersonConfig';
import AskPersonPanel from './AskPersonPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const TEAM: AskPersonWorkspace = {
  personal: false,
  teamId: 'team_1',
  teamName: 'Support',
};
const PERSONAL: AskPersonWorkspace = {
  personal: true,
  teamId: null,
  teamName: '',
};

const makeNode = (config: Record<string, unknown> = {}): Node => ({
  id: 'ask_1',
  type: 'ask_person',
  position: { x: 0, y: 0 },
  data: {
    title: 'Approve refund',
    config: {
      ...createDefaultAskPersonConfig({ approve: 'Approve', reject: 'Reject' }),
      ...config,
    },
  },
});

describe('AskPersonPanel', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    listMembers.mockReset();
    listMembers.mockResolvedValue({
      members: [
        { user_id: 'u1', email: 'lena@example.com', role: 'team_admin' },
        { user_id: 'u1', email: 'lena@example.com', role: 'team_admin' },
        { user_id: 'u2', email: 'dana@example.com', role: 'team_member' },
      ],
    });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = (
    node = makeNode(),
    workspace = TEAM,
    savedFieldKeys: string[] = [],
  ) => {
    const onUpdate = vi.fn();
    const onRemoveBranch = vi.fn();
    act(() => {
      root.render(
        <AskPersonPanel
          node={node}
          onUpdate={onUpdate}
          nodes={[node]}
          edges={[]}
          workspace={workspace}
          onRemoveBranch={onRemoveBranch}
          savedFieldKeys={savedFieldKeys}
        />,
      );
    });
    return { onUpdate, onRemoveBranch };
  };

  const button = (text: string) =>
    Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes(text),
    ) as HTMLButtonElement | undefined;

  const labelled = (label: string) =>
    Array.from(container.querySelectorAll('label'))
      .filter((l) => l.textContent === label)
      .map((l) => document.getElementById(l.htmlFor) as HTMLInputElement);

  const type = (input: HTMLInputElement, value: string) =>
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!;
      setter.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });

  const lastConfig = (onUpdate: ReturnType<typeof vi.fn>) =>
    onUpdate.mock.calls.at(-1)![0].config;

  it('lays out the sections of the mock, in order', () => {
    render();
    const headings = Array.from(container.querySelectorAll('h3')).map(
      (h) => h.textContent,
    );
    expect(headings).toEqual([
      'agents.workflow.askPerson.answers',
      'agents.workflow.askPerson.details',
      'agents.workflow.askPerson.whoTitle',
      'agents.workflow.askPerson.ifNobody',
      'agents.workflow.builder.output',
    ]);
    expect(container.textContent).toContain('agents.workflow.askPerson.intro');
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.noAnswerWhen',
    );
    // The Message field has no hint under it, only Add context.
    expect(container.textContent).not.toContain(
      'agents.workflow.askPerson.messageHint',
    );
    expect(container.textContent).toContain(
      'agents.workflow.variables.addContext',
    );
  });

  it('edits an answer label and keeps its handle', () => {
    const { onUpdate } = render();
    const [first] = labelled('agents.workflow.askPerson.answerRow');
    type(first, 'Approve the refund');
    expect(lastConfig(onUpdate).answers).toEqual([
      { label: 'Approve the refund', sourceHandle: 'approve' },
      { label: 'Reject', sourceHandle: 'reject' },
    ]);
  });

  it('removes an answer and its edges', () => {
    const { onUpdate, onRemoveBranch } = render();
    const trash = container.querySelectorAll(
      '[aria-label="agents.workflow.askPerson.removeAnswer"]',
    );
    expect(trash).toHaveLength(2);
    act(() => (trash[1] as HTMLButtonElement).click());
    expect(lastConfig(onUpdate).answers).toEqual([
      { label: 'Approve', sourceHandle: 'approve' },
    ]);
    expect(onRemoveBranch).toHaveBeenCalledWith('reject');
  });

  it('keeps the last answer: no trash on a single one', () => {
    render(makeNode({ answers: [{ label: 'OK', sourceHandle: 'approve' }] }));
    expect(
      container.querySelector(
        '[aria-label="agents.workflow.askPerson.removeAnswer"]',
      ),
    ).toBeNull();
  });

  it('adds an answer with a new handle, up to four', () => {
    const { onUpdate } = render();
    const add = button('agents.workflow.askPerson.addAnswer')!;
    expect(add.getAttribute('data-variant')).toBe('outline');
    act(() => add.click());
    expect(lastConfig(onUpdate).answers[2]).toEqual({
      label: '',
      sourceHandle: 'answer_1',
    });

    render(
      makeNode({
        answers: ['A', 'B', 'C', 'D'].map((label, i) => ({
          label,
          sourceHandle: `answer_${i + 1}`,
        })),
      }),
    );
    expect(button('agents.workflow.askPerson.addAnswer')).toBeUndefined();
  });

  it('adds a field and names its key from the label', () => {
    const { onUpdate } = render();
    act(() => button('agents.workflow.askPerson.addField')!.click());
    expect(lastConfig(onUpdate).fields).toEqual([
      { key: '', label: '', type: 'text', default: '', options: [] },
    ]);

    const field = {
      key: '',
      label: '',
      type: 'text',
      default: '',
      options: [],
    };
    const next = render(makeNode({ fields: [field] }));
    const [name] = labelled('agents.workflow.askPerson.fieldName');
    type(name, 'Refund amount');
    expect(lastConfig(next.onUpdate).fields[0].key).toBe('refund_amount');
  });

  const textField = (label: string, key: string) => ({
    key,
    label,
    type: 'text',
    default: '',
    options: [],
  });

  it('keeps a saved field’s key when it is renamed, and shows it', () => {
    const { onUpdate } = render(
      makeNode({ fields: [textField('Amount', 'amount')] }),
      TEAM,
      ['amount'],
    );
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.fieldVariableHint',
    );
    const [name] = labelled('agents.workflow.askPerson.fieldName');
    type(name, 'Refund total');
    expect(lastConfig(onUpdate).fields[0]).toMatchObject({
      label: 'Refund total',
      key: 'amount',
    });
  });

  it('leaves other fields’ keys alone when one is removed', () => {
    const { onUpdate } = render(
      makeNode({
        fields: [
          textField('Amount', 'amount'),
          textField('Amount', 'amount_2'),
        ],
      }),
    );
    const trash = container.querySelectorAll(
      '[aria-label="agents.workflow.askPerson.removeField"]',
    );
    act(() => (trash[0] as HTMLButtonElement).click());
    expect(
      lastConfig(onUpdate).fields.map((f: { key: string }) => f.key),
    ).toEqual(['amount_2']);
  });

  it('saves a team-only choice as the starter in Personal', () => {
    const { onUpdate } = render(
      makeNode({ ask: { mode: 'roles', role: 'admin', people: [] } }),
      PERSONAL,
    );
    const [savedAs] = labelled('agents.workflow.askPerson.savedAs');
    type(savedAs, 'review');
    expect(lastConfig(onUpdate).ask.mode).toBe('starter');
  });

  it('asks for choices only on a choice field', () => {
    const field = (type: string) => ({
      key: 'plan',
      label: 'Plan',
      type,
      default: '',
      options: type === 'choice' ? ['Full'] : [],
    });
    render(makeNode({ fields: [field('text')] }));
    expect(labelled('agents.workflow.askPerson.fieldOptions')).toHaveLength(0);

    const { onUpdate } = render(makeNode({ fields: [field('choice')] }));
    const [choices] = labelled('agents.workflow.askPerson.fieldOptions');
    expect(choices.value).toBe('Full');
    type(choices, 'Full, Partial,');
    expect(lastConfig(onUpdate).fields[0].options).toEqual(['Full', 'Partial']);
    // Saved back, the typed text (its trailing comma too) stays put.
    render(
      makeNode({
        fields: [{ ...field('choice'), options: ['Full', 'Partial'] }],
      }),
    );
    expect(labelled('agents.workflow.askPerson.fieldOptions')[0].value).toBe(
      'Full, Partial,',
    );
  });

  it('shows one line for Who is asked in Personal', () => {
    render(makeNode(), PERSONAL);
    expect(container.querySelector('[role="radiogroup"]')).toBeNull();
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.who.personal',
    );
  });

  it('picks who is asked in a team', () => {
    const { onUpdate } = render();
    const radios = container.querySelectorAll('[role="radio"]');
    expect(radios).toHaveLength(3);
    expect(radios[0].getAttribute('aria-checked')).toBe('true');
    act(() => (radios[1] as HTMLButtonElement).click());
    expect(lastConfig(onUpdate).ask).toEqual({
      mode: 'roles',
      role: 'admin',
      people: [],
    });
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.who.hint',
    );
  });

  it('picks the role with an xs ToggleGroup', () => {
    const { onUpdate } = render(
      makeNode({ ask: { mode: 'roles', role: 'admin', people: [] } }),
    );
    const group = container.querySelector(
      '[aria-label="agents.workflow.askPerson.who.roleLabel"]',
    )!;
    expect(group).not.toBeNull();
    const editors = Array.from(group.querySelectorAll('button')).find(
      (b) => b.textContent === 'agents.workflow.askPerson.who.editors',
    )!;
    act(() => editors.click());
    expect(lastConfig(onUpdate).ask.role).toBe('editor');
  });

  it('loads the team’s members for Specific people', async () => {
    render(
      makeNode({ ask: { mode: 'people', role: 'admin', people: ['u2'] } }),
    );
    await act(async () => {});
    expect(listMembers).toHaveBeenCalledWith('team_1', null);
    // The picked person shows by email on the picker's trigger.
    expect(container.textContent).toContain('dana@example.com');
  });

  it('says the members failed to load, with Retry, keeping the picks', async () => {
    listMembers.mockReset().mockRejectedValueOnce(new Error('offline'));
    render(
      makeNode({ ask: { mode: 'people', role: 'admin', people: ['u2'] } }),
    );
    await act(async () => {});
    const alert = container.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('settings.teams.membersLoadError');
    // The pick still shows, by id, on the trigger.
    expect(container.textContent).toContain('u2');

    listMembers.mockResolvedValueOnce({
      members: [{ user_id: 'u2', email: 'dana@example.com' }],
    });
    await act(async () => button('retry')!.click());
    expect(listMembers).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.textContent).toContain('dana@example.com');
  });

  it('labels the people picker as a field', async () => {
    render(
      makeNode({ ask: { mode: 'people', role: 'admin', people: ['u2'] } }),
    );
    await act(async () => {});
    const [trigger] = labelled(
      'agents.form.advanced.unattended.who.peopleLabel',
    );
    expect(trigger).toBeTruthy();
    expect(trigger.textContent).toContain('dana@example.com');
  });

  it('does not load members until Specific people is picked', () => {
    render();
    expect(listMembers).not.toHaveBeenCalled();
  });

  it('saves the answer under Saved as', () => {
    const { onUpdate } = render();
    const [savedAs] = labelled('agents.workflow.askPerson.savedAs');
    type(savedAs, 'review');
    expect(lastConfig(onUpdate).output_variable).toBe('review');
  });
});
