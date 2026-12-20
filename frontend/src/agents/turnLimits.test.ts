import { describe, expect, it } from 'vitest';

import {
  SHIPPED_TURN_LIMITS,
  isTurnLimitInvalid,
  offersTurnLimits,
  turnLimitDefaults,
  turnLimitsConfigToSave,
} from './turnLimits';

describe('turnLimitDefaults', () => {
  it("reads the instance's limits off /api/config", () => {
    expect(
      turnLimitDefaults({
        max_tool_iterations: 40,
        agent_turn_deadline_seconds: 300,
        internal_search_max_calls: 0,
      }),
    ).toEqual({
      max_tool_rounds: 40,
      turn_deadline_seconds: 300,
      max_search_calls: 0,
    });
  });

  it("holds an operator's value inside the agent's bounds, so a row switches on valid", () => {
    expect(
      turnLimitDefaults({
        max_tool_iterations: 40,
        agent_turn_deadline_seconds: 200_000,
        internal_search_max_calls: 5000,
      }),
    ).toEqual({
      max_tool_rounds: 40,
      turn_deadline_seconds: 86_400,
      max_search_calls: 1000,
    });
  });

  it('keeps the shipped defaults for a backend that sends none', () => {
    expect(turnLimitDefaults({})).toEqual(SHIPPED_TURN_LIMITS);
    expect(turnLimitDefaults(null)).toEqual(SHIPPED_TURN_LIMITS);
    expect(turnLimitDefaults({ max_tool_iterations: '9' })).toEqual(
      SHIPPED_TURN_LIMITS,
    );
  });
});

describe('isTurnLimitInvalid', () => {
  it.each([
    ['max_tool_rounds', 0, true],
    ['max_tool_rounds', 1, false],
    ['max_tool_rounds', 201, true],
    ['turn_deadline_seconds', 0, false],
    ['turn_deadline_seconds', 86_401, true],
    ['max_search_calls', 1000, false],
    ['max_search_calls', -1, true],
    ['max_search_calls', 2.5, true],
    ['max_search_calls', Number.NaN, true],
    ['max_search_calls', null, false],
  ] as const)('%s = %s is invalid: %s', (key, value, invalid) => {
    expect(isTurnLimitInvalid(key, value)).toBe(invalid);
  });
});

describe('offersTurnLimits', () => {
  it.each([
    ['', true],
    [null, true],
    ['classic', true],
    ['react', true],
    ['Agentic', true],
    ['research', false],
    ['workflow', false],
  ])('%s: %s', (agentType, offered) => {
    expect(offersTurnLimits(agentType)).toBe(offered);
  });
});

describe('turnLimitsConfigToSave', () => {
  it('sends a hidden invalid limit as null and keeps the valid ones', () => {
    expect(
      turnLimitsConfigToSave(
        { max_tool_rounds: 0, max_search_calls: 5, turn_deadline_seconds: 60 },
        'research',
      ),
    ).toEqual({
      max_tool_rounds: null,
      max_search_calls: 5,
      turn_deadline_seconds: 60,
    });
  });

  it('leaves the config alone where the limits show', () => {
    const config = { max_tool_rounds: 0 };
    expect(turnLimitsConfigToSave(config, 'classic')).toBe(config);
  });
});
