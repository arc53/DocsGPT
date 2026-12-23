import type { Model } from '../../models/types';
import { PRESET_PROMPT_IDS } from '../../prompts/promptAccess';
import type { Agent } from '../types';

/** What the caller may put on the step: the ids its pickers list. */
export type AgentCopyLists = {
  /** Saved prompts the step's picker lists (presets need none). */
  promptIds: ReadonlySet<string>;
  sourceIds: ReadonlySet<string>;
  folderIds: ReadonlySet<string>;
  toolIds: ReadonlySet<string>;
  /** The models a step can run, hidden ones included. */
  models: readonly Model[];
};

/** An agent's settings as an AI Agent step's config. */
export type AgentCopy = {
  /** The config fields to set on the step. */
  patch: Record<string, unknown>;
  /** The JSON schema as the step's schema field shows it; empty for none. */
  schemaText: string;
  /** The agent's prompt is one the caller can't attach: the step keeps its own. */
  promptKept: boolean;
  /** Sources, folders and tools of the agent the caller can't use here. */
  leftOut: number;
};

// The agent types a step offers; another one runs as Classic.
const STEP_AGENT_TYPES = new Set(['classic', 'research']);

/**
 * The agent's knowledge sources: its first source and the rest, each once
 * (an agent can hold its first source in `sources` too).
 */
export const agentSourceIds = (agent: Agent): string[] =>
  [...new Set([agent.source, ...(agent.sources ?? [])])].filter(
    (id): id is string => Boolean(id) && id !== 'default',
  );

/** The agent's prompt: a saved prompt's id or a preset's name. */
export const agentPromptId = (agent: Agent): string =>
  agent.prompt_id || 'default';

/** Whether a step can start from the agent: a saved classic agent. */
export const canStartFrom = (agent: Agent): boolean =>
  Boolean(agent.id) && !agent.workflow && agent.agent_type !== 'workflow';

/**
 * Whether a step has nothing a copy would replace: no prompt (no saved one
 * and no text), knowledge, tools or schema. Its agent type and model are
 * defaults, not something to keep.
 *
 * Args:
 *   config: The step's config.
 *
 * Returns:
 *   True when copying an agent onto it needs no confirmation.
 */
export function isBlankAgentStep(config: Record<string, unknown>): boolean {
  const listed = (key: string) => {
    const value = config[key];
    return Array.isArray(value) && value.length > 0;
  };
  // A graph saved without the key runs the backend's default text.
  const text = config.system_prompt;
  return (
    !config.prompt_id &&
    typeof text === 'string' &&
    text.trim() === '' &&
    !listed('sources') &&
    !listed('folders') &&
    !listed('tools') &&
    (config.json_schema === undefined || config.json_schema === null)
  );
}

/**
 * An agent's prompt, knowledge, tools, agent type, model and JSON schema as
 * values for an AI Agent step: a copy, not a link. The prompt goes by
 * reference (its id, a preset by name); one the caller can't attach is left
 * off, so the step keeps its own. Sources, folders and tools the caller
 * can't pick here are left out and counted; a model the step can't run
 * leaves the step's model as it is.
 *
 * Args:
 *   agent: The agent from the agents list.
 *   lists: What the step's pickers offer the caller.
 *
 * Returns:
 *   The config patch, the schema text, and what couldn't be copied.
 */
export function stepConfigFromAgent(
  agent: Agent,
  lists: AgentCopyLists,
): AgentCopy {
  const patch: Record<string, unknown> = {};

  const promptId = agentPromptId(agent);
  const promptKept =
    !PRESET_PROMPT_IDS.includes(promptId) && !lists.promptIds.has(promptId);
  if (!promptKept) patch.prompt_id = promptId;

  const sources = agentSourceIds(agent);
  const folders = agent.folders ?? [];
  const tools = agent.tools ?? [];
  patch.sources = sources.filter((id) => lists.sourceIds.has(id));
  patch.folders = folders.filter((id) => lists.folderIds.has(id));
  patch.tools = tools.filter((id) => lists.toolIds.has(id));
  const leftOut =
    sources.length +
    folders.length +
    tools.length -
    (patch.sources as string[]).length -
    (patch.folders as string[]).length -
    (patch.tools as string[]).length;

  patch.agent_type = STEP_AGENT_TYPES.has(agent.agent_type)
    ? agent.agent_type
    : 'classic';

  const model = lists.models.find((item) => item.id === agent.default_model_id);
  if (model) {
    patch.model_id = model.id;
    patch.llm_name = model.provider || '';
  }

  const schema = agent.json_schema ?? undefined;
  patch.json_schema = schema;
  return {
    patch,
    schemaText: schema ? JSON.stringify(schema, null, 2) : '',
    promptKept,
    leftOut,
  };
}
