import { describe, expect, it } from 'vitest';

import { agentUseCount, agentUseCounts } from './resourceUsage';

describe('agentUseCounts', () => {
  it('counts listed workflows apart from the other agents', () => {
    expect(
      agentUseCounts({
        agents: [
          { id: 'a1', name: 'Helpdesk' },
          { id: 'w1', name: 'Triage', agent_type: 'workflow' },
        ],
        others: 0,
        others_workflows: 0,
      }),
    ).toEqual({ agents: 1, workflows: 1 });
  });

  // A teammate's workflow the caller can't open reads as a workflow, as a
  // listed one does, not as an agent.
  it('counts hidden workflows as workflows and the other hidden uses as agents', () => {
    const usage = { agents: [], others: 3, others_workflows: 2 };
    expect(agentUseCounts(usage)).toEqual({ agents: 1, workflows: 2 });
    expect(agentUseCount(usage)).toBe(3);
  });

  it('counts every hidden use as an agent when an older server sends no kinds', () => {
    expect(agentUseCounts({ agents: [], others: 2 })).toEqual({
      agents: 2,
      workflows: 0,
    });
  });

  it('counts nothing for a missing use', () => {
    expect(agentUseCounts(undefined)).toEqual({ agents: 0, workflows: 0 });
  });
});
