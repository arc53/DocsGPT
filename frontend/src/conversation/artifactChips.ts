import type { ToolCallsType } from './types';

/** One chip per file a completed tool call produced. */
export type ArtifactChip = {
  id: string;
  ref?: string;
  label: string;
  /** The artifact's title, when its tool reported one. */
  title?: string;
  /** The file's name; unset for a note or todo. */
  filename?: string;
  /** The version the latest call produced. */
  version?: number;
  toolName: string;
  callId: string;
};

/** Display name for a tool, used when an artifact reported no filename. */
export function formatToolName(toolName: string | undefined): string {
  if (!toolName) return '';
  // Display-name overrides for tools whose label differs from the formatted key.
  const overrides: Record<string, string> = {
    artifact_generator: 'Artifact',
  };
  if (overrides[toolName]) return overrides[toolName];
  return toolName
    .split('_')
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1).toLowerCase())
    .join(' ');
}

/**
 * One entry per artifact, not per tool call: a single call (``run_code``) can
 * write several files, and only the first was reachable before. An artifact
 * that several calls saved (each save adds a version) gets one chip, placed
 * where it first appeared and described by the latest call. For links, order
 * by last write instead so a repeated filename picks the final save.
 */
export function deriveArtifactChips(
  toolCalls: ToolCallsType[] | undefined,
  jobArtifacts?: JobArtifact[],
  order: 'first' | 'last' = 'first',
): ArtifactChip[] {
  const chips = new Map<string, ArtifactChip>();
  addTurnArtifacts(chips, toolCalls, jobArtifacts, order);
  return [...chips.values()];
}

/** Add a turn to the index, returning whether the list changed. */
function addTurnArtifacts(
  chips: Map<string, ArtifactChip>,
  toolCalls: ToolCallsType[] | undefined,
  jobArtifacts: JobArtifact[] | undefined,
  order: 'first' | 'last',
): boolean {
  const writes = collectArtifactChips(toolCalls);
  const previousSize = chips.size;
  for (const chip of writes) {
    // An edit may omit the stable ref. Its version belongs to this save only.
    chip.ref ??= chips.get(chip.id)?.ref;
    if (order === 'last') chips.delete(chip.id);
    chips.set(chip.id, chip);
  }
  // A job report can repeat a file from the call that launched it.
  for (const chip of jobArtifactChips(jobArtifacts)) {
    if (!chips.has(chip.id)) chips.set(chip.id, chip);
  }
  return writes.length > 0 || chips.size !== previousSize;
}

/**
 * A file a background job wrote, listed on the reply that reports the job
 * (``metadata.job_artifacts``); the turn that started the job keeps it too.
 */
export type JobArtifact = {
  id: string;
  filename?: string;
  ref?: string;
  version?: number;
  tool_name?: string;
  job_id?: string;
};

/** ``metadata.job_artifacts`` as stored, keeping only well-formed entries. */
export function readJobArtifacts(value: unknown): JobArtifact[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const text = (entry: Record<string, unknown>, key: string) =>
    typeof entry[key] === 'string' && entry[key] ? entry[key] : undefined;
  const files = value.flatMap((raw): JobArtifact[] => {
    if (!raw || typeof raw !== 'object') return [];
    const entry = raw as Record<string, unknown>;
    const id = text(entry, 'id');
    if (!id) return [];
    return [
      {
        id,
        filename: text(entry, 'filename'),
        ref: text(entry, 'ref'),
        version: typeof entry.version === 'number' ? entry.version : undefined,
        tool_name: text(entry, 'tool_name'),
        job_id: text(entry, 'job_id'),
      },
    ];
  });
  return files.length ? files : undefined;
}

function jobArtifactChips(
  jobArtifacts: JobArtifact[] | undefined,
): ArtifactChip[] {
  return (jobArtifacts ?? []).map((artifact) => ({
    id: artifact.id,
    ref: artifact.ref,
    label:
      artifact.filename || formatToolName(artifact.tool_name) || 'Artifact',
    filename: artifact.filename,
    version: artifact.version,
    toolName: artifact.tool_name ?? '',
    callId: artifact.job_id ?? '',
  }));
}

/**
 * Each answer can refer to earlier files by name or ref. Keep the last
 * version seen up to that answer, so a later edit cannot retarget its links.
 * Turns without writes share the previous list.
 */
export function conversationArtifactsByTurn(
  queries: { tool_calls?: ToolCallsType[]; job_artifacts?: JobArtifact[] }[],
): ArtifactChip[][] {
  const chips = new Map<string, ArtifactChip>();
  let available: ArtifactChip[] = [];
  return queries.map((query) => {
    if (
      addTurnArtifacts(chips, query.tool_calls, query.job_artifacts, 'last')
    ) {
      available = [...chips.values()];
    }
    return available;
  });
}

function collectArtifactChips(
  toolCalls: ToolCallsType[] | undefined,
): ArtifactChip[] {
  return (toolCalls ?? [])
    .filter((toolCall) => toolCall.status === 'completed')
    .flatMap((toolCall) => {
      const produced = toolCall.artifacts?.length
        ? toolCall.artifacts
        : toolCall.artifact_id
          ? [{ id: toolCall.artifact_id, filename: undefined, ref: undefined }]
          : [];
      return produced.map((artifact) => ({
        id: artifact.id,
        ref: artifact.ref ?? undefined,
        // The file's own name is what the user recognises; the tool that made
        // it ("Code Executor") tells them nothing about which file this is.
        label:
          artifact.filename || formatToolName(toolCall.tool_name) || 'Artifact',
        title:
          'title' in artifact && artifact.title ? artifact.title : undefined,
        filename: artifact.filename || undefined,
        version:
          'version' in artifact && typeof artifact.version === 'number'
            ? artifact.version
            : undefined,
        toolName: toolCall.tool_name,
        callId: toolCall.call_id,
      }));
    });
}
