// An agent's per-turn limits (`config.max_tool_rounds`,
// `config.turn_deadline_seconds`, `config.max_search_calls`) and their bounds,
// as the server validates them (`docsgpt.guardrails.config`). Null or absent
// keeps the instance's setting; 0 sets no deadline and no search limit.

export type TurnLimitKey =
  'max_tool_rounds' | 'turn_deadline_seconds' | 'max_search_calls';

export const TURN_LIMIT_BOUNDS: Record<
  TurnLimitKey,
  { min: number; max: number }
> = {
  max_tool_rounds: { min: 1, max: 200 },
  turn_deadline_seconds: { min: 0, max: 86_400 },
  max_search_calls: { min: 0, max: 1000 },
};

/** The instance's value of each limit: what a switched-on row starts from. */
export type TurnLimitDefaults = Record<TurnLimitKey, number>;

/**
 * The shipped defaults of MAX_TOOL_ITERATIONS, AGENT_TURN_DEADLINE_SECONDS
 * and INTERNAL_SEARCH_MAX_CALLS, used until /api/config answers.
 */
export const SHIPPED_TURN_LIMITS: TurnLimitDefaults = {
  max_tool_rounds: 25,
  turn_deadline_seconds: 0,
  max_search_calls: 20,
};

// The /api/config field that carries each instance setting.
const CONFIG_FIELDS: Record<TurnLimitKey, string> = {
  max_tool_rounds: 'max_tool_iterations',
  turn_deadline_seconds: 'agent_turn_deadline_seconds',
  max_search_calls: 'internal_search_max_calls',
};

/**
 * Read the instance's limits off an /api/config response, each held inside
 * the agent's bounds (an operator may set more than an agent may), so a row
 * switches on valid. A missing or malformed field keeps the shipped default.
 */
export function turnLimitDefaults(config: unknown): TurnLimitDefaults {
  const c = (config ?? {}) as Record<string, unknown>;
  const read = (key: TurnLimitKey): number => {
    const value = c[CONFIG_FIELDS[key]];
    if (typeof value !== 'number' || !Number.isInteger(value))
      return SHIPPED_TURN_LIMITS[key];
    const { min, max } = TURN_LIMIT_BOUNDS[key];
    return Math.min(max, Math.max(min, value));
  };
  return {
    max_tool_rounds: read('max_tool_rounds'),
    turn_deadline_seconds: read('turn_deadline_seconds'),
    max_search_calls: read('max_search_calls'),
  };
}

/**
 * True when a limit is set and the server would reject it; unset is valid. A
 * switched-on field left empty is NaN, so it is invalid too.
 */
export function isTurnLimitInvalid(
  key: TurnLimitKey,
  value: number | null | undefined,
): boolean {
  if (value === null || value === undefined) return false;
  const { min, max } = TURN_LIMIT_BOUNDS[key];
  return !Number.isInteger(value) || value < min || value > max;
}

/**
 * Agent types whose turn runs in tool rounds (`LLMHandler`), the loop these
 * limits stop. A research agent runs its own steps and timeout; a workflow
 * has its own editor.
 */
const ROUND_AGENT_TYPES = new Set(['', 'classic', 'react', 'agentic']);

/**
 * Whether the per-turn limits apply to an agent of this type.
 *
 * Args:
 *   agentType: The agent's type; empty is classic.
 */
export function offersTurnLimits(
  agentType: string | null | undefined,
): boolean {
  return ROUND_AGENT_TYPES.has((agentType ?? '').trim().toLowerCase());
}

const TURN_LIMIT_KEYS: TurnLimitKey[] = [
  'max_tool_rounds',
  'turn_deadline_seconds',
  'max_search_calls',
];

/**
 * The limits a save sends as null: for a type the limits don't apply to, the
 * hidden ones the server would refuse.
 *
 * Args:
 *   config: The agent config as the form holds it.
 *   agentType: The agent's type.
 *
 * Returns:
 *   The keys `turnLimitsConfigToSave` sets to null; none for a type that
 *   shows the limits.
 */
export function hiddenInvalidTurnLimits(
  config: Partial<Record<TurnLimitKey, number | null>>,
  agentType: string | null | undefined,
): TurnLimitKey[] {
  if (offersTurnLimits(agentType)) return [];
  return TURN_LIMIT_KEYS.filter((key) => isTurnLimitInvalid(key, config[key]));
}

/**
 * The agent config a save sends. For a type the limits don't apply to, the
 * form hides them, so a value the server would refuse is sent as null (the
 * instance's setting) rather than refusing a save over a field nobody sees.
 *
 * Args:
 *   config: The agent config as the form holds it.
 *   agentType: The agent's type.
 *
 * Returns:
 *   The config with its hidden invalid limits null; the same object when
 *   nothing changes.
 */
export function turnLimitsConfigToSave<
  T extends Partial<Record<TurnLimitKey, number | null>>,
>(config: T, agentType: string | null | undefined): T {
  const invalid = hiddenInvalidTurnLimits(config, agentType);
  if (invalid.length === 0) return config;
  const next = { ...config };
  for (const key of invalid) next[key] = null as T[TurnLimitKey];
  return next;
}
