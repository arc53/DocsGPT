import { describe, expect, it } from 'vitest';

import { promptIndexForArtifactVersion } from './artifactPrompts';
import type { ToolCallsType } from './types';

const call = (
  id: string,
  version: number | null | undefined,
  status: ToolCallsType['status'] = 'completed',
): ToolCallsType =>
  ({
    tool_name: 'artifact_generator',
    action_name: 'generate',
    call_id: `call-${id}-${version}`,
    arguments: {},
    status,
    artifact_id: id,
    artifacts: [{ id, version }],
  }) as ToolCallsType;

describe('promptIndexForArtifactVersion', () => {
  it('finds the turn that produced the version, not the first turn that touched the artifact', () => {
    const queries = [
      { tool_calls: [call('artifact-1', 1)] },
      { tool_calls: [call('artifact-1', 2)] },
      { tool_calls: [call('artifact-1', 3)] },
    ];

    expect(promptIndexForArtifactVersion(queries, 'artifact-1', 2)).toBe(1);
  });

  it('finds the first turn that produced a version a later run reused', () => {
    const queries = [
      { tool_calls: [call('artifact-1', 1)] },
      { tool_calls: [call('artifact-1', 2)] },
      { tool_calls: [call('artifact-1', 2)] },
    ];

    expect(promptIndexForArtifactVersion(queries, 'artifact-1', 2)).toBe(1);
  });

  it('returns null when no call produced that version', () => {
    const queries = [
      { tool_calls: [call('artifact-1', 1)] },
      { tool_calls: [call('artifact-1', 2)] },
    ];

    expect(promptIndexForArtifactVersion(queries, 'artifact-1', 9)).toBeNull();
  });

  it('ignores calls that did not complete', () => {
    const queries = [
      { tool_calls: [call('artifact-1', 1, 'error')] },
      { tool_calls: [call('artifact-1', 2)] },
    ];

    expect(promptIndexForArtifactVersion(queries, 'artifact-1', 1)).toBeNull();
    expect(promptIndexForArtifactVersion(queries, 'artifact-1', 2)).toBe(1);
  });

  it('returns null when a legacy call carries no version', () => {
    const queries = [
      {
        tool_calls: [
          {
            ...call('artifact-1', 1),
            artifacts: undefined,
          },
        ],
      },
    ];

    expect(promptIndexForArtifactVersion(queries, 'artifact-1', 1)).toBeNull();
  });
});
