import type { TFunction } from 'i18next';
import type { Edge, Node } from 'reactflow';

import type {
  AskPersonAnswer,
  AskPersonAsk,
  AskPersonField,
  AskPersonFieldType,
  AskPersonNodeConfig,
  AskPersonWait,
} from '../types/workflow';

/** The handle of the way out taken when nobody answers in time. */
export const NO_ANSWER_HANDLE = 'no_answer';

/** An Ask a Person step offers one to four answers. */
export const MAX_ANSWERS = 4;

/** How long a step may wait, shortest first; `3d` is the default. */
export const WAIT_OPTIONS: AskPersonWait[] = ['1h', '1d', '3d', '7d', '30d'];
export const DEFAULT_WAIT: AskPersonWait = '3d';

export const FIELD_TYPES: AskPersonFieldType[] = [
  'text',
  'long_text',
  'choice',
  'number',
];

const ASK_MODES: AskPersonAsk['mode'][] = ['starter', 'roles', 'people'];

/**
 * A new step's config: Approve and Reject, asking whoever started the run,
 * waiting up to three days.
 *
 * Args:
 *   labels: The two answers' labels, in the author's language.
 *
 * Returns:
 *   The config, with the `approve` and `reject` handles.
 */
export function createDefaultAskPersonConfig(labels: {
  approve: string;
  reject: string;
}): AskPersonNodeConfig {
  return {
    message: '',
    answers: [
      { label: labels.approve, sourceHandle: 'approve' },
      { label: labels.reject, sourceHandle: 'reject' },
    ],
    fields: [],
    ask: { mode: 'starter', role: 'admin', people: [] },
    wait: DEFAULT_WAIT,
    output_variable: '',
  };
}

const asString = (value: unknown): string =>
  typeof value === 'string' ? value : '';

/**
 * A saved config read into the shape the builder edits: every key present,
 * unknown values replaced by the defaults, other keys kept. Answers and
 * fields keep their order, handles and keys as saved, so the edges that leave
 * them survive.
 *
 * Args:
 *   raw: The node's data as the API returned it.
 *
 * Returns:
 *   The config.
 */
export function normalizeAskPersonConfig(raw: unknown): AskPersonNodeConfig {
  const data = (raw && typeof raw === 'object' ? raw : {}) as Record<
    string,
    unknown
  >;
  const answers = Array.isArray(data.answers)
    ? (data.answers as Record<string, unknown>[])
        .filter((answer) => answer && typeof answer === 'object')
        .map((answer) => ({
          label: asString(answer.label),
          sourceHandle: asString(answer.sourceHandle),
        }))
    : [];
  const fields = Array.isArray(data.fields)
    ? (data.fields as Record<string, unknown>[])
        .filter((field) => field && typeof field === 'object')
        .map((field) => {
          const type = FIELD_TYPES.includes(field.type as AskPersonFieldType)
            ? (field.type as AskPersonFieldType)
            : 'text';
          return {
            key: asString(field.key),
            label: asString(field.label),
            type,
            default: asString(field.default),
            options:
              type === 'choice' && Array.isArray(field.options)
                ? field.options.map(String)
                : [],
          };
        })
    : [];
  const ask = (
    data.ask && typeof data.ask === 'object' ? data.ask : {}
  ) as Record<string, unknown>;
  return {
    // Keys the builder doesn't edit here (`stream_output`) stay as saved.
    ...data,
    message: asString(data.message),
    answers,
    fields,
    ask: {
      mode: ASK_MODES.includes(ask.mode as AskPersonAsk['mode'])
        ? (ask.mode as AskPersonAsk['mode'])
        : 'starter',
      role: ask.role === 'editor' ? 'editor' : 'admin',
      people: Array.isArray(ask.people) ? ask.people.map(String) : [],
    },
    wait: WAIT_OPTIONS.includes(data.wait as AskPersonWait)
      ? (data.wait as AskPersonWait)
      : DEFAULT_WAIT,
    output_variable: asString(data.output_variable),
  };
}

/**
 * A handle for a new answer: `answer_N`, the lowest N from 1 that no answer
 * holds. A label edit never changes a handle, so edges stay attached.
 *
 * Args:
 *   answers: The answers already there.
 *
 * Returns:
 *   An unused handle.
 */
export function nextAnswerHandle(answers: AskPersonAnswer[]): string {
  const used = new Set(answers.map((answer) => answer.sourceHandle));
  let index = 1;
  while (used.has(`answer_${index}`)) index += 1;
  return `answer_${index}`;
}

/**
 * A field's variable name from its label: lower case, letters, digits and
 * underscores, made unique among the node's other fields. A label with no
 * Latin letters or digits (Japanese, Russian) becomes `field_<n>`.
 *
 * Args:
 *   label: The field's label.
 *   taken: The keys the node's other fields hold.
 *   position: The field's place in the list, from 1, for the fallback.
 *
 * Returns:
 *   The key; empty while the label is.
 */
export function fieldKeyFromLabel(
  label: string,
  taken: string[],
  position: number,
): string {
  if (!label.trim()) return '';
  let base = label
    .normalize('NFKD')
    .replace(/[̀-ͯ]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '');
  if (!base) base = `field_${position}`;
  if (/^[0-9]/.test(base)) base = `field_${base}`;
  const used = new Set(taken);
  if (!used.has(base)) return base;
  let suffix = 2;
  while (used.has(`${base}_${suffix}`)) suffix += 1;
  return `${base}_${suffix}`;
}

/**
 * The fields with each key derived again from its label, in order, so two
 * fields never share one.
 *
 * Args:
 *   fields: The fields as edited.
 *
 * Returns:
 *   The fields with their keys.
 */
export function withFieldKeys(fields: AskPersonField[]): AskPersonField[] {
  const taken: string[] = [];
  return fields.map((field, index) => {
    const key = fieldKeyFromLabel(field.label, taken, index + 1);
    if (key) taken.push(key);
    return { ...field, key };
  });
}

/**
 * A choice field's options from what the author typed: separated by commas
 * (the Chinese and Japanese ones too), trimmed, empty entries dropped.
 *
 * Args:
 *   text: The typed list.
 *
 * Returns:
 *   The options.
 */
export function parseChoiceOptions(text: string): string[] {
  return text
    .split(/[,，、]/)
    .map((option) => option.trim())
    .filter(Boolean);
}

/** A problem with one Ask a Person step: a locale key and its values. */
export type AskPersonProblem = {
  key: string;
  values?: Record<string, string | number>;
};

const PROBLEM = 'agents.workflow.validation.askPerson';

/**
 * What stops an Ask a Person step from running: no answers or more than
 * four, an empty or repeated answer, an answer that leads nowhere, an edge
 * from a way out the step doesn't have, a field without a name, two fields
 * with one name, a choice without choices, and a place inside a loop.
 *
 * Args:
 *   node: The step.
 *   edges: The workflow's edges.
 *
 * Returns:
 *   The problems, in the order the panel shows the parts.
 */
export function askPersonProblems(
  node: Node,
  edges: Edge[],
): AskPersonProblem[] {
  const problems: AskPersonProblem[] = [];
  const config = normalizeAskPersonConfig(node.data?.config);
  if (node.parentNode) problems.push({ key: `${PROBLEM}.inLoop` });

  const { answers } = config;
  if (answers.length === 0) problems.push({ key: `${PROBLEM}.noAnswers` });
  if (answers.length > MAX_ANSWERS)
    problems.push({
      key: `${PROBLEM}.tooManyAnswers`,
      values: { max: MAX_ANSWERS },
    });

  const handles = new Set<string>();
  const repeated = new Set<string>();
  answers.forEach((answer, index) => {
    if (!answer.label.trim())
      problems.push({
        key: `${PROBLEM}.answerLabel`,
        values: { index: index + 1 },
      });
    const handle = answer.sourceHandle.trim();
    if (!handle || handle === NO_ANSWER_HANDLE || handles.has(handle))
      repeated.add(handle || `#${index + 1}`);
    handles.add(handle);
  });
  repeated.forEach((handle) =>
    problems.push({ key: `${PROBLEM}.answerHandle`, values: { handle } }),
  );

  const outgoing = edges.filter((edge) => edge.source === node.id);
  answers.forEach((answer) => {
    const handle = answer.sourceHandle.trim();
    if (handle && !outgoing.some((edge) => edge.sourceHandle === handle))
      problems.push({
        key: `${PROBLEM}.answerNoConnection`,
        values: { answer: answer.label.trim() || handle },
      });
  });
  outgoing.forEach((edge) => {
    const handle = edge.sourceHandle || '';
    if (handle !== NO_ANSWER_HANDLE && !handles.has(handle))
      problems.push({ key: `${PROBLEM}.unknownBranch`, values: { handle } });
  });

  const keys = new Set<string>();
  config.fields.forEach((field, index) => {
    if (!field.label.trim() || !field.key.trim()) {
      problems.push({
        key: `${PROBLEM}.fieldLabel`,
        values: { index: index + 1 },
      });
      return;
    }
    if (keys.has(field.key))
      problems.push({ key: `${PROBLEM}.fieldKey`, values: { key: field.key } });
    keys.add(field.key);
    if (field.type === 'choice' && field.options.length === 0)
      problems.push({
        key: `${PROBLEM}.choiceOptions`,
        values: { field: field.label },
      });
  });
  return problems;
}

/**
 * How long a step waits, as a duration ("3 days").
 *
 * Args:
 *   t: The translator.
 *   wait: The step's wait.
 */
export function waitLabel(t: TFunction, wait: AskPersonWait): string {
  return t(`agents.workflow.askPerson.wait.${wait}`);
}

/**
 * Who a step asks, as a short name: "Whoever started the run", "Admins",
 * "Editors and Admins", or "3 people". In Personal it is always whoever
 * started the run, whatever the config says.
 *
 * Args:
 *   t: The translator.
 *   ask: The step's `ask`.
 *   personal: The workflow lives in Personal.
 */
export function askedLabel(
  t: TFunction,
  ask: AskPersonAsk,
  personal = false,
): string {
  if (personal || ask.mode === 'starter')
    return t('agents.workflow.askPerson.who.starter');
  if (ask.mode === 'roles')
    return t(
      ask.role === 'editor'
        ? 'agents.workflow.askPerson.who.editors'
        : 'agents.workflow.askPerson.who.admins',
    );
  return t('agents.workflow.askPerson.who.peopleCount', {
    count: ask.people.length,
  });
}

/**
 * The line under a step's title: who is asked and how long it waits
 * ("Admins · up to 3 days").
 *
 * Args:
 *   t: The translator.
 *   config: The step's config.
 *   personal: The workflow lives in Personal.
 */
export function askPersonMeta(
  t: TFunction,
  config: Pick<AskPersonNodeConfig, 'ask' | 'wait'>,
  personal = false,
): string {
  return t('agents.workflow.askPerson.meta', {
    who: askedLabel(t, config.ask, personal),
    wait: waitLabel(t, config.wait),
    interpolation: { escapeValue: false },
  });
}

/** Where the workflow lives, as the Ask a Person step needs it. */
export type AskPersonWorkspace = {
  /** Personal: only whoever started the run can be asked. */
  personal: boolean;
  /** The team the workflow lives in; null in Personal. */
  teamId: string | null;
  /** The team's name, for "Anyone with the role in {{team}}". */
  teamName: string;
};

/**
 * Where the workflow lives: the workspace its agent names, else (a new
 * workflow) the one the app is in.
 *
 * Args:
 *   holder: The workflow agent's `workspace`, when it has one.
 *   currentId: The workspace the app is in (`personal` or a team id).
 *   rows: The caller's workspaces, for the team's name.
 *
 * Returns:
 *   Personal or the team, with its id and name.
 */
export function askPersonWorkspace(
  holder:
    { kind: 'personal' | 'team'; team_id?: string | null } | null | undefined,
  currentId: unknown,
  rows: unknown,
): AskPersonWorkspace {
  const current =
    typeof currentId === 'string' && currentId && currentId !== 'personal'
      ? currentId
      : null;
  const teamId = holder
    ? holder.kind === 'team'
      ? (holder.team_id ?? null)
      : null
    : current;
  if (!teamId) return { personal: true, teamId: null, teamName: '' };
  const row = Array.isArray(rows)
    ? (rows as { id?: string; name?: string }[]).find((r) => r?.id === teamId)
    : undefined;
  return { personal: false, teamId, teamName: row?.name ?? '' };
}
