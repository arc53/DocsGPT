import type { TFunction } from 'i18next';
import type { Edge, Node } from 'reactflow';
import { describe, expect, it } from 'vitest';

import {
  askedLabel,
  askPersonConfigToSave,
  askPersonMeta,
  askPersonProblems,
  askPersonSavedFieldKeys,
  askPersonWorkspace,
  createDefaultAskPersonConfig,
  fieldKeyFromLabel,
  nextAnswerHandle,
  normalizeAskPersonConfig,
  parseChoiceOptions,
  renameField,
  waitLabel,
} from './askPersonConfig';

// Keys with their values, so a test can read what was filled in.
const t = ((key: string, values?: Record<string, unknown>) => {
  if (!values) return key;
  const shown = Object.entries(values)
    .filter(([name]) => name !== 'interpolation')
    .map(([name, value]) => `${name}=${value}`);
  return shown.length ? `${key}(${shown.join(',')})` : key;
}) as unknown as TFunction;

const LABELS = { approve: 'Approve', reject: 'Reject' };

const askNode = (
  config: Record<string, unknown> = {},
  extra: Partial<Node> = {},
): Node => ({
  id: 'ask_1',
  type: 'ask_person',
  position: { x: 0, y: 0 },
  data: {
    title: 'Approve refund',
    config: {
      ...createDefaultAskPersonConfig(LABELS),
      message: 'Refund {{ agent.amount }}?',
      ...config,
    },
  },
  ...extra,
});

const edge = (sourceHandle: string, target = 'end'): Edge => ({
  id: `e_${sourceHandle}`,
  source: 'ask_1',
  target,
  sourceHandle,
});

const keys = (node: Node, edges: Edge[], personal = false) =>
  askPersonProblems(node, edges, personal).map((problem) => problem.key);

describe('createDefaultAskPersonConfig', () => {
  it('emits the shared shape: Approve / Reject, starter, three days', () => {
    expect(createDefaultAskPersonConfig(LABELS)).toEqual({
      message: '',
      answers: [
        { label: 'Approve', sourceHandle: 'approve' },
        { label: 'Reject', sourceHandle: 'reject' },
      ],
      fields: [],
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '3d',
      output_variable: '',
    });
  });
});

describe('normalizeAskPersonConfig', () => {
  it('fills every key of an empty config', () => {
    expect(normalizeAskPersonConfig(undefined)).toEqual({
      message: '',
      answers: [],
      fields: [],
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '3d',
      output_variable: '',
    });
  });

  it('keeps saved handles and keys, and drops options off non-choice fields', () => {
    const config = normalizeAskPersonConfig({
      message: 'Refund {{ agent.amount }}',
      answers: [{ label: 'Renew', sourceHandle: 'answer_3' }],
      fields: [
        { key: 'amount', label: 'Amount', type: 'number', options: ['x'] },
        { key: 'plan', label: 'Plan', type: 'choice', options: ['A', 'B'] },
        { key: 'odd', label: 'Odd', type: 'date' },
      ],
      ask: { mode: 'people', role: 'editor', people: ['u1'] },
      wait: '7d',
      output_variable: 'review',
    });
    expect(config.answers).toEqual([
      { label: 'Renew', sourceHandle: 'answer_3' },
    ]);
    expect(config.fields.map((f) => [f.key, f.type, f.options])).toEqual([
      ['amount', 'number', []],
      ['plan', 'choice', ['A', 'B']],
      ['odd', 'text', []],
    ]);
    expect(config.ask).toEqual({
      mode: 'people',
      role: 'editor',
      people: ['u1'],
    });
    expect(config.wait).toBe('7d');
  });

  it('keeps keys it does not edit, such as stream_output', () => {
    const config = normalizeAskPersonConfig({ stream_output: 'none' });
    expect((config as unknown as Record<string, unknown>).stream_output).toBe(
      'none',
    );
  });

  it('asks whoever started the run in Personal, whatever was saved', () => {
    const saved = { ask: { mode: 'roles', role: 'editor', people: ['u1'] } };
    expect(normalizeAskPersonConfig(saved, true).ask.mode).toBe('starter');
    expect(normalizeAskPersonConfig(saved).ask.mode).toBe('roles');
  });

  it('reads a config saved nested under config first, as the engine does, and keeps it flat', () => {
    const config = normalizeAskPersonConfig({
      message: 'outer',
      config: {
        message: 'Refund {{ agent.amount }}',
        ask: { mode: 'roles', role: 'editor' },
        wait: '7d',
      },
    });
    expect(config.message).toBe('Refund {{ agent.amount }}');
    expect(config.ask.mode).toBe('roles');
    expect(config.wait).toBe('7d');
    expect('config' in config).toBe(false);
    // Not an object: the flat keys are read.
    expect(
      normalizeAskPersonConfig({ message: 'flat', config: 'x' }).message,
    ).toBe('flat');
  });

  it('reads a number saved as a field default as text, not a boolean', () => {
    const config = normalizeAskPersonConfig({
      fields: [
        { key: 'amount', label: 'Amount', type: 'number', default: 500 },
        { key: 'rate', label: 'Rate', type: 'number', default: 0.5 },
        { key: 'ok', label: 'OK', default: true },
      ],
    });
    expect(config.fields.map((field) => field.default)).toEqual([
      '500',
      '0.5',
      '',
    ]);
  });

  it('reads an unknown wait or mode as the default', () => {
    const config = normalizeAskPersonConfig({
      wait: '2w',
      ask: { mode: 'group', role: 'owner' },
    });
    expect(config.wait).toBe('3d');
    expect(config.ask).toEqual({ mode: 'starter', role: 'admin', people: [] });
  });
});

describe('askPersonConfigToSave', () => {
  it('saves Personal steps as asking whoever started the run', () => {
    const config = createDefaultAskPersonConfig(LABELS);
    const roles = { ...config, ask: { ...config.ask, mode: 'roles' as const } };
    expect(askPersonConfigToSave(roles, true).ask.mode).toBe('starter');
    expect(askPersonConfigToSave(roles, false)).toBe(roles);
  });
});

describe('askPersonSavedFieldKeys', () => {
  it('reads each step’s field keys from the saved payload', () => {
    const payload = JSON.stringify({
      nodes: [
        { id: 'a1', type: 'agent', data: {} },
        {
          id: 'ask_1',
          type: 'ask_person',
          data: { fields: [{ key: 'amount', label: 'Amount' }] },
        },
      ],
    });
    expect(askPersonSavedFieldKeys(payload)).toEqual({ ask_1: ['amount'] });
    expect(askPersonSavedFieldKeys(null)).toEqual({});
  });
});

describe('nextAnswerHandle', () => {
  it('takes the lowest free answer_N, never no_answer', () => {
    const answers = [
      { label: 'Approve', sourceHandle: 'approve' },
      { label: 'Reject', sourceHandle: 'reject' },
    ];
    expect(nextAnswerHandle(answers)).toBe('answer_1');
    expect(
      nextAnswerHandle([
        ...answers,
        { label: 'Ask legal', sourceHandle: 'answer_1' },
      ]),
    ).toBe('answer_2');
  });
});

describe('field keys', () => {
  it('slugs the label', () => {
    expect(fieldKeyFromLabel('Refund amount', [], 1)).toBe('refund_amount');
    expect(fieldKeyFromLabel('Note to the customer!', [], 2)).toBe(
      'note_to_the_customer',
    );
    expect(fieldKeyFromLabel('Café réponse', [], 1)).toBe('cafe_reponse');
  });

  it('falls back to field_N for a label with no Latin letters', () => {
    expect(fieldKeyFromLabel('返金額', [], 3)).toBe('field_3');
    expect(fieldKeyFromLabel('2024 total', [], 1)).toBe('field_2024_total');
  });

  it('is empty while the label is', () => {
    expect(fieldKeyFromLabel('  ', [], 1)).toBe('');
  });

  it('keeps keys unique within the node', () => {
    expect(fieldKeyFromLabel('Amount', ['amount'], 2)).toBe('amount_2');
    expect(fieldKeyFromLabel('amount', ['amount', 'amount_2'], 3)).toBe(
      'amount_3',
    );
  });

  it('steps around the names the answer itself takes', () => {
    expect(fieldKeyFromLabel('Comment', [], 1)).toBe('comment_2');
    expect(fieldKeyFromLabel('Answer', [], 1)).toBe('answer_2');
    expect(fieldKeyFromLabel('By', ['by_2'], 1)).toBe('by_3');
  });

  const field = (label: string, key: string) => ({
    key,
    label,
    type: 'text' as const,
    default: '',
    options: [],
  });

  it('derives only the renamed field’s key, never the others’', () => {
    const fields = [field('Amount', 'amount'), field('Amount', 'amount_2')];
    // Removing the first leaves the second's key alone.
    expect(fields.slice(1).map((f) => f.key)).toEqual(['amount_2']);
    const renamed = renameField(fields, 0, 'Refund');
    expect(renamed.map((f) => f.key)).toEqual(['refund', 'amount_2']);
  });

  it('follows the label until a save holds the key', () => {
    const fields = [field('Amount', 'amount')];
    expect(renameField(fields, 0, 'Total')[0].key).toBe('total');
    expect(renameField(fields, 0, 'Total', ['amount'])[0]).toMatchObject({
      label: 'Total',
      key: 'amount',
    });
    // A saved key the backend refuses is not kept.
    expect(
      renameField([field('Comment', 'comment')], 0, 'Note', ['comment'])[0].key,
    ).toBe('note');
  });

  it('parses choices separated by any kind of comma', () => {
    expect(parseChoiceOptions('全額，一部、なし')).toEqual([
      '全額',
      '一部',
      'なし',
    ]);
  });

  it('parses comma-separated choices', () => {
    expect(parseChoiceOptions(' Full, Partial ,, None ')).toEqual([
      'Full',
      'Partial',
      'None',
    ]);
  });
});

describe('askPersonProblems', () => {
  const connected = [edge('approve'), edge('reject')];

  it('passes a connected default step', () => {
    expect(keys(askNode(), connected)).toEqual([]);
  });

  it('needs at least one answer and at most four', () => {
    expect(keys(askNode({ answers: [] }), [])).toContain(
      'agents.workflow.validation.askPerson.noAnswers',
    );
    const five = Array.from({ length: 5 }, (_, i) => ({
      label: `A${i}`,
      sourceHandle: `answer_${i + 1}`,
    }));
    expect(
      keys(
        askNode({ answers: five }),
        five.map((a) => edge(a.sourceHandle)),
      ),
    ).toEqual(['agents.workflow.validation.askPerson.tooManyAnswers']);
  });

  it('refuses an empty label and a repeated or reserved handle', () => {
    const problems = askPersonProblems(
      askNode({
        answers: [
          { label: ' ', sourceHandle: 'approve' },
          { label: 'Again', sourceHandle: 'approve' },
          { label: 'Late', sourceHandle: 'no_answer' },
        ],
      }),
      [edge('approve'), edge('no_answer')],
    );
    expect(problems).toContainEqual({
      key: 'agents.workflow.validation.askPerson.answerLabel',
      values: { index: 1 },
    });
    // One line, naming no handle: the author never sees one.
    expect(
      problems.filter(
        (p) => p.key === 'agents.workflow.validation.askPerson.answerHandle',
      ),
    ).toEqual([{ key: 'agents.workflow.validation.askPerson.answerHandle' }]);
  });

  it('needs every answer connected, but not No answer', () => {
    const problems = askPersonProblems(askNode(), [edge('approve')]);
    expect(problems).toEqual([
      {
        key: 'agents.workflow.validation.askPerson.answerNoConnection',
        values: { answer: 'Reject' },
      },
    ]);
  });

  it('flags an edge from a way out the step no longer has', () => {
    expect(keys(askNode(), [...connected, edge('answer_9')])).toEqual([
      'agents.workflow.validation.askPerson.unknownBranch',
    ]);
    expect(keys(askNode(), [...connected, edge('no_answer')])).toEqual([]);
  });

  it('needs named fields with unique keys, and choices for a choice', () => {
    const field = (label: string, key: string, type = 'text') => ({
      key,
      label,
      type,
      default: '',
      options: [],
    });
    expect(
      keys(
        askNode({
          fields: [
            field('', ''),
            field('Amount', 'amount'),
            field('Amount', 'amount'),
            field('Plan', 'plan', 'choice'),
          ],
        }),
        connected,
      ),
    ).toEqual([
      'agents.workflow.validation.askPerson.fieldLabel',
      'agents.workflow.validation.askPerson.fieldKey',
      'agents.workflow.validation.askPerson.choiceOptions',
    ]);
  });

  it('needs a message, as a new step has none', () => {
    expect(keys(askNode({ message: ' ' }), connected)).toEqual([
      'agents.workflow.validation.askPerson.message',
    ]);
  });

  it('refuses a field saved under a name the answer takes', () => {
    expect(
      askPersonProblems(
        askNode({
          fields: [
            { key: 'comment', label: 'Comment', type: 'text', options: [] },
            { key: '2x', label: 'Two', type: 'text', options: [] },
          ],
        }),
        connected,
      ),
    ).toEqual([
      {
        key: 'agents.workflow.validation.askPerson.fieldVariable',
        values: { field: 'Comment', key: 'comment' },
      },
      {
        key: 'agents.workflow.validation.askPerson.fieldVariable',
        values: { field: 'Two', key: '2x' },
      },
    ]);
  });

  it('needs somebody named for Specific people, in a team only', () => {
    const node = askNode({
      ask: { mode: 'people', role: 'admin', people: [] },
    });
    expect(keys(node, connected)).toEqual([
      'agents.workflow.validation.askPerson.noPeople',
    ]);
    expect(keys(node, connected, true)).toEqual([]);
  });

  it('refuses more than one connection from one way out', () => {
    expect(
      askPersonProblems(askNode(), [
        ...connected,
        edge('approve', 'other'),
        edge('no_answer'),
        { ...edge('no_answer', 'other'), id: 'e_no_answer_2' },
      ]),
    ).toEqual([
      {
        key: 'agents.workflow.validation.askPerson.answerConnections',
        values: { answer: 'Approve' },
      },
      { key: 'agents.workflow.validation.askPerson.noAnswerConnections' },
    ]);
  });

  it('refuses a step inside a loop', () => {
    expect(keys(askNode({}, { parentNode: 'loop_1' }), connected)).toEqual([
      'agents.workflow.validation.askPerson.inLoop',
    ]);
  });
});

describe('labels', () => {
  it('names the wait as a duration', () => {
    expect(waitLabel(t, '1h')).toBe('agents.workflow.askPerson.wait.1h');
  });

  it('names who is asked, always the starter in Personal', () => {
    const ask = { mode: 'roles' as const, role: 'admin' as const, people: [] };
    expect(askedLabel(t, ask)).toBe('agents.workflow.askPerson.who.admins');
    expect(askedLabel(t, { ...ask, role: 'editor' })).toBe(
      'agents.workflow.askPerson.who.editors',
    );
    expect(askedLabel(t, ask, true)).toBe(
      'agents.workflow.askPerson.who.starter',
    );
    expect(askedLabel(t, { ...ask, mode: 'people', people: ['a', 'b'] })).toBe(
      'agents.workflow.askPerson.who.peopleCount(count=2)',
    );
  });

  it('joins who and how long into the meta line', () => {
    expect(
      askPersonMeta(t, {
        ask: { mode: 'roles', role: 'admin', people: [] },
        wait: '3d',
      }),
    ).toBe(
      'agents.workflow.askPerson.meta(who=agents.workflow.askPerson.who.admins,wait=agents.workflow.askPerson.wait.3d)',
    );
  });
});

describe('askPersonWorkspace', () => {
  const rows = [{ id: 'team_1', name: 'Customer Support' }];

  it('follows the workflow agent’s workspace', () => {
    expect(
      askPersonWorkspace({ kind: 'team', team_id: 'team_1' }, 'personal', rows),
    ).toEqual({
      personal: false,
      teamId: 'team_1',
      teamName: 'Customer Support',
    });
    expect(askPersonWorkspace({ kind: 'personal' }, 'team_1', rows)).toEqual({
      personal: true,
      teamId: null,
      teamName: '',
    });
  });

  it('uses the app’s workspace for a new workflow', () => {
    expect(askPersonWorkspace(undefined, 'team_1', rows).teamName).toBe(
      'Customer Support',
    );
    expect(askPersonWorkspace(undefined, 'personal', rows).personal).toBe(true);
    // A store without the workspace slice reads as Personal.
    expect(askPersonWorkspace(undefined, [], []).personal).toBe(true);
  });
});
