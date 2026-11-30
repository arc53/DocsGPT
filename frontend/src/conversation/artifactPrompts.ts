import type { ToolCallsType } from './types';

export function promptIndexForArtifactVersion(
  queries: { tool_calls?: ToolCallsType[] }[],
  artifactId: string,
  version: number,
): number | null {
  for (let index = queries.length - 1; index >= 0; index -= 1) {
    const calls = queries[index].tool_calls ?? [];
    for (let callIndex = calls.length - 1; callIndex >= 0; callIndex -= 1) {
      const call = calls[callIndex];
      if (call.status !== 'completed') continue;
      const produced = call.artifacts?.some(
        (artifact) =>
          artifact.id === artifactId && artifact.version === version,
      );
      if (produced) return index;
    }
  }
  return null;
}
