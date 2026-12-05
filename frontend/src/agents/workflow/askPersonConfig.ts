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

/** Who a step (or an agent's unattended approval) may ask, in the order the forms offer them. */
export const ASK_MODES: AskPersonAsk['mode'][] = ['starter', 'roles', 'people'];

/**
 * Names the answer record itself takes, which a field's key may not use (the
 * backend's `ASK_PERSON_RESERVED_KEYS`).
 */
export const ASK_PERSON_RESERVED_KEYS = [
  'answer',
  'answer_id',
  'comment',
  'by',
  'by_id',
  'at',
  'expired',
];

/** The parts of the answer record a later step reads, besides the fields. */
export const ASK_PERSON_RECORD_KEYS = ['answer', 'comment', 'by'];

const IDENTIFIER = /^[A-Za-z_][A-Za-z0-9_]*$/;

/**
 * Whether a field may be saved under `key`: a variable name that the answer
 * record doesn't take itself.
 */
export function isUsableFieldKey(key: string): boolean {
  return IDENTIFIER.test(key) && !ASK_PERSON_RESERVED_KEYS.includes(key);
}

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

const isObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);

/**
 * A saved config read into the shape the builder edits: every key present,
 * unknown values replaced by the defaults, other keys kept. Answers and
 * fields keep their order, handles and keys as saved, so the edges that leave
 * them survive. In Personal the step asks whoever started the run, whatever
 * was saved (a workflow moved from a team, a template adopted into Personal).
 * A config saved nested under `config` (an imported or hand-written
 * workflow) is read from there first, as the engine reads it, and comes out
 * flat.
 *
 * Args:
 *   raw: The node's data as the API returned it.
 *   personal: The workflow lives in Personal.
 *
 * Returns:
 *   The config.
 */
export function normalizeAskPersonConfig(
  raw: unknown,
  personal = false,
): AskPersonNodeConfig {
  const outer = isObject(raw) ? raw : {};
  const { config: nested, ...flat } = outer;
  const data = isObject(nested) ? nested : flat;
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
            // A number reads as its text, as the backend's schema takes it.
            default:
              typeof field.default === 'number'
                ? String(field.default)
                : asString(field.default),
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
      mode:
        !personal && ASK_MODES.includes(ask.mode as AskPersonAsk['mode'])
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
 * The config a save sends: in Personal the step asks whoever started the run,
 * which is the only choice the backend takes there.
 *
 * Args:
 *   config: The node's config.
 *   personal: The workflow lives in Personal.
 *
 * Returns:
 *   The config, its `ask.mode` `starter` in Personal.
 */
export function askPersonConfigToSave<T extends { ask?: AskPersonAsk }>(
  config: T,
  personal: boolean,
): T {
  if (!personal || !config?.ask || config.ask.mode === 'starter') return config;
  return { ...config, ask: { ...config.ask, mode: 'starter' } };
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
 * underscores, made unique among the node's other fields and kept clear of
 * the names the answer record takes (`comment` becomes `comment_2`). A label
 * with no Latin letters or digits (Japanese, Russian) becomes `field_<n>`.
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
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '');
  if (!base) base = `field_${position}`;
  if (/^[0-9]/.test(base)) base = `field_${base}`;
  const used = new Set([...taken, ...ASK_PERSON_RESERVED_KEYS]);
  if (!used.has(base)) return base;
  let suffix = 2;
  while (used.has(`${base}_${suffix}`)) suffix += 1;
  return `${base}_${suffix}`;
}

/**
 * The fields with one field renamed. Its key follows the new label until a
 * save holds it: a key in `fixedKeys` (what the last save or load had) stays
 * whatever the label becomes, so steps that read it keep working. Other
 * fields' keys never change, so removing or renaming one field leaves the
 * rest alone. A fixed key the backend would refuse is not kept.
 *
 * Args:
 *   fields: The fields as they are.
 *   index: The renamed field's place.
 *   label: Its new label.
 *   fixedKeys: The node's field keys as last saved.
 *
 * Returns:
 *   The fields.
 */
export function renameField(
  fields: AskPersonField[],
  index: number,
  label: string,
  fixedKeys: string[] = [],
): AskPersonField[] {
  return fields.map((field, i) => {
    if (i !== index) return field;
    if (
      field.key &&
      fixedKeys.includes(field.key) &&
      isUsableFieldKey(field.key)
    )
      return { ...field, label };
    const taken = fields
      .filter((_, other) => other !== index)
      .map((other) => other.key)
      .filter(Boolean);
    return { ...field, label, key: fieldKeyFromLabel(label, taken, index + 1) };
  });
}

/**
 * Each Ask a Person step's field keys in a saved workflow payload, the ones
 * a rename keeps (`renameField`).
 *
 * Args:
 *   payload: The payload last loaded or saved, as JSON; null before one.
 *
 * Returns:
 *   The keys by node id.
 */
export function askPersonSavedFieldKeys(
  payload: string | null,
): Record<string, string[]> {
  const keys: Record<string, string[]> = {};
  if (!payload) return keys;
  let nodes: unknown;
  try {
    nodes = (JSON.parse(payload) as { nodes?: unknown }).nodes;
  } catch {
    return keys;
  }
  if (!Array.isArray(nodes)) return keys;
  nodes.forEach((node) => {
    if (node?.type !== 'ask_person' || typeof node.id !== 'string') return;
    keys[node.id] = normalizeAskPersonConfig(node.data)
      .fields.map((field) => field.key)
      .filter(Boolean);
  });
  return keys;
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
 * What stops an Ask a Person step from running, the backend's save checks
 * apart from reaching an end: no message, no answers or more than four, an
 * empty or repeated answer, an answer that leads nowhere or more than one
 * way, an edge from a way out the step doesn't have, a field without a name,
 * two fields with one name or one the answer itself takes, a choice without
 * choices, Specific people with nobody named, and a place inside a loop.
 *
 * Args:
 *   node: The step.
 *   edges: The workflow's edges.
 *   personal: The workflow lives in Personal, where the step asks whoever
 *     started the run whatever its config says.
 *
 * Returns:
 *   The problems, in the order the panel shows the parts.
 */
export function askPersonProblems(
  node: Node,
  edges: Edge[],
  personal = false,
): AskPersonProblem[] {
  const problems: AskPersonProblem[] = [];
  const config = normalizeAskPersonConfig(node.data?.config, personal);
  if (node.parentNode) problems.push({ key: `${PROBLEM}.inLoop` });
  if (!config.message.trim()) problems.push({ key: `${PROBLEM}.message` });

  const { answers } = config;
  if (answers.length === 0) problems.push({ key: `${PROBLEM}.noAnswers` });
  if (answers.length > MAX_ANSWERS)
    problems.push({
      key: `${PROBLEM}.tooManyAnswers`,
      values: { max: MAX_ANSWERS },
    });

  const handles = new Set<string>();
  let badHandle = false;
  answers.forEach((answer, index) => {
    if (!answer.label.trim())
      problems.push({
        key: `${PROBLEM}.answerLabel`,
        values: { index: index + 1 },
      });
    const handle = answer.sourceHandle.trim();
    if (!handle || handle === NO_ANSWER_HANDLE || handles.has(handle))
      badHandle = true;
    handles.add(handle);
  });
  // Only edited data gets here (the builder makes the handles): the way out
  // is an id the author never sees, so the line names none.
  if (badHandle) problems.push({ key: `${PROBLEM}.answerHandle` });

  const outgoing = edges.filter((edge) => edge.source === node.id);
  answers.forEach((answer) => {
    const handle = answer.sourceHandle.trim();
    if (handle && !outgoing.some((edge) => edge.sourceHandle === handle))
      problems.push({
        key: `${PROBLEM}.answerNoConnection`,
        values: { answer: answer.label.trim() || handle },
      });
  });
  const counted = new Map<string, number>();
  outgoing.forEach((edge) => {
    const handle = edge.sourceHandle || '';
    if (handle !== NO_ANSWER_HANDLE && !handles.has(handle))
      problems.push({ key: `${PROBLEM}.unknownBranch`, values: { handle } });
    counted.set(handle, (counted.get(handle) ?? 0) + 1);
  });
  counted.forEach((count, handle) => {
    if (count < 2) return;
    if (handle === NO_ANSWER_HANDLE)
      problems.push({ key: `${PROBLEM}.noAnswerConnections` });
    else if (handles.has(handle))
      problems.push({
        key: `${PROBLEM}.answerConnections`,
        values: {
          answer:
            answers
              .find((a) => a.sourceHandle.trim() === handle)
              ?.label.trim() || handle,
        },
      });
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
    if (!isUsableFieldKey(field.key))
      problems.push({
        key: `${PROBLEM}.fieldVariable`,
        values: { field: field.label, key: field.key },
      });
    else if (keys.has(field.key))
      problems.push({ key: `${PROBLEM}.fieldKey`, values: { key: field.key } });
    keys.add(field.key);
    if (field.type === 'choice' && field.options.length === 0)
      problems.push({
        key: `${PROBLEM}.choiceOptions`,
        values: { field: field.label },
      });
  });

  if (config.ask.mode === 'people' && config.ask.people.length === 0)
    problems.push({ key: `${PROBLEM}.noPeople` });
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
