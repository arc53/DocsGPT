import { type AccessFields, isOwner } from '../utils/accessUtils';

export interface SkippedFile {
  file: string;
  reason: string;
}

export interface ConvertSummary {
  /** The wiki the conversion copied the source into; absent for a blank source enabled in place. */
  sourceId?: string;
  pagesCreated: number;
  skipped: SkippedFile[];
  /** Agents moved from the original to the copy. */
  agentsMoved: number;
  /** The agents move once the copy's pages are indexed, after the task. */
  agentsMovePending: boolean;
}

export interface ConvertOptions {
  /** Point the owner's agents that use the original at the copy. */
  moveAgents: boolean;
  /** Sent as the Idempotency-Key header: a repeat with the same key reuses the copy. */
  idempotencyKey?: string;
}

/**
 * Whether the caller may copy a source into a wiki: its owner, or a member of
 * the team that owns it. The copy is a new source of the owner's, with none
 * of the original's shares, so an editor of someone else's source could not
 * open it (the server refuses them too).
 */
export function canCopyToWiki(item: AccessFields): boolean {
  return isOwner(item) || item.origin === 'team';
}

export type ConvertStart =
  | { status: 'enabled' }
  | { status: 'task'; taskId: string }
  | { status: 'forbidden' }
  | { status: 'conflict'; message?: string }
  | { status: 'error'; message?: string };

export type ConvertPoll =
  | { status: 'pending' }
  | { status: 'done'; summary: ConvertSummary }
  | { status: 'failed'; message?: string };

interface ConvertService {
  convertToWiki: (
    sourceId: string,
    token: string | null,
    options: ConvertOptions,
  ) => Promise<Response>;
  getTaskStatus: (taskId: string, token: string | null) => Promise<Response>;
}

export async function startWikiConversion(
  service: Pick<ConvertService, 'convertToWiki'>,
  sourceId: string,
  token: string | null,
  options: ConvertOptions = { moveAgents: false },
): Promise<ConvertStart> {
  let response: Response;
  try {
    response = await service.convertToWiki(sourceId, token, options);
  } catch {
    return { status: 'error' };
  }
  const data = await response.json().catch(() => ({}));
  if (response.ok && data?.success) {
    if (data.task_id) return { status: 'task', taskId: data.task_id };
    return { status: 'enabled' };
  }
  if (response.status === 403) return { status: 'forbidden' };
  if (response.status === 409)
    return { status: 'conflict', message: data?.message };
  return { status: 'error', message: data?.message };
}

function parseSummary(result: unknown): ConvertSummary {
  const r = (result || {}) as Record<string, unknown>;
  const skipped = Array.isArray(r.skipped) ? (r.skipped as SkippedFile[]) : [];
  return {
    ...(typeof r.source_id === 'string' ? { sourceId: r.source_id } : {}),
    pagesCreated: Number(r.pages_created) || 0,
    skipped,
    agentsMoved: Number(r.agents_moved) || 0,
    agentsMovePending: r.agents_move_pending === true,
  };
}

export function interpretTaskStatus(
  status: string | undefined,
  result: unknown,
): ConvertPoll {
  if (status === 'SUCCESS')
    return { status: 'done', summary: parseSummary(result) };
  if (status === 'FAILURE') {
    const message =
      typeof result === 'string'
        ? result
        : ((result as Record<string, unknown>)?.message as string | undefined);
    return { status: 'failed', message };
  }
  return { status: 'pending' };
}

export async function pollTaskOnce(
  service: Pick<ConvertService, 'getTaskStatus'>,
  taskId: string,
  token: string | null,
): Promise<ConvertPoll> {
  let response: Response;
  try {
    response = await service.getTaskStatus(taskId, token);
  } catch {
    return { status: 'pending' };
  }
  if (!response.ok) return { status: 'pending' };
  const data = await response.json().catch(() => ({}));
  return interpretTaskStatus(data?.status, data?.result);
}
