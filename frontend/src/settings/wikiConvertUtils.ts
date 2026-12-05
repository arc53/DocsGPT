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
}

export interface ConvertOptions {
  /** Point the owner's agents that use the original at the copy. */
  moveAgents: boolean;
}

export type ConvertStart =
  | { status: 'enabled' }
  | { status: 'task'; taskId: string }
  | { status: 'forbidden' }
  | { status: 'unsupported' }
  | { status: 'conflict'; message?: string }
  | { status: 'error'; message?: string };

/**
 * Whether an answer from a wiki route (create, convert, a page write) says
 * the vector store can't change single chunks, so it can't hold a wiki
 * (`code: wiki_unsupported`). Its message is English; the UI words it with
 * `settings.sources.wiki.unsupported`.
 *
 * @param body The response's JSON, if it parsed.
 */
export function isWikiUnsupported(body: unknown): boolean {
  return (
    !!body &&
    typeof body === 'object' &&
    (body as Record<string, unknown>).code === 'wiki_unsupported'
  );
}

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
  if (isWikiUnsupported(data)) return { status: 'unsupported' };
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
