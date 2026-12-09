import { describe, expect, it, vi } from 'vitest';

import {
  canCopyToWiki,
  interpretTaskStatus,
  pollTaskOnce,
  startWikiConversion,
} from './wikiConvertUtils';

const jsonResponse = (status: number, body: unknown): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  }) as unknown as Response;

describe('startWikiConversion', () => {
  it('returns enabled for a blank source ({enabled:true}, no task)', async () => {
    const convertToWiki = vi
      .fn()
      .mockResolvedValue(jsonResponse(200, { success: true, enabled: true }));

    const result = await startWikiConversion({ convertToWiki }, 'src-1', 'tok');

    expect(convertToWiki).toHaveBeenCalledWith('src-1', 'tok', {
      moveAgents: false,
    });
    expect(result).toEqual({ status: 'enabled' });
  });

  it('asks the server to move the agents when the option is on', async () => {
    const convertToWiki = vi
      .fn()
      .mockResolvedValue(jsonResponse(200, { success: true, task_id: 't-9' }));

    await startWikiConversion({ convertToWiki }, 'src-1', 'tok', {
      moveAgents: true,
    });

    expect(convertToWiki).toHaveBeenCalledWith('src-1', 'tok', {
      moveAgents: true,
    });
  });

  it('returns the task id for a fileful source', async () => {
    const convertToWiki = vi
      .fn()
      .mockResolvedValue(jsonResponse(200, { success: true, task_id: 't-9' }));

    const result = await startWikiConversion({ convertToWiki }, 'src-1', 'tok');

    expect(result).toEqual({ status: 'task', taskId: 't-9' });
  });

  it('maps 403 to forbidden', async () => {
    const convertToWiki = vi.fn().mockResolvedValue(jsonResponse(403, {}));
    const result = await startWikiConversion({ convertToWiki }, 'src-1', 'tok');
    expect(result).toEqual({ status: 'forbidden' });
  });

  it('maps 409 to conflict with the server message', async () => {
    const convertToWiki = vi
      .fn()
      .mockResolvedValue(jsonResponse(409, { message: 'still ingesting' }));
    const result = await startWikiConversion({ convertToWiki }, 'src-1', 'tok');
    expect(result).toEqual({ status: 'conflict', message: 'still ingesting' });
  });

  it('maps a network throw to a generic error', async () => {
    const convertToWiki = vi.fn().mockRejectedValue(new Error('offline'));
    const result = await startWikiConversion({ convertToWiki }, 'src-1', 'tok');
    expect(result).toEqual({ status: 'error' });
  });
});

describe('interpretTaskStatus', () => {
  it('parses a SUCCESS summary (copy, pages, skipped list, agents)', () => {
    const result = interpretTaskStatus('SUCCESS', {
      status: 'converted',
      source_id: 'copy-1',
      pages_created: 12,
      skipped: [{ file: 'a.png', reason: 'unsupported' }],
      agents_moved: 2,
    });
    expect(result).toEqual({
      status: 'done',
      summary: {
        sourceId: 'copy-1',
        pagesCreated: 12,
        skipped: [{ file: 'a.png', reason: 'unsupported' }],
        agentsMoved: 2,
        agentsMovePending: false,
      },
    });
  });

  it('reads a move that waits for the wiki to be indexed', () => {
    const result = interpretTaskStatus('SUCCESS', {
      source_id: 'copy-1',
      agents_moved: 0,
      agents_move_pending: true,
    });
    expect(result.status === 'done' && result.summary.agentsMovePending).toBe(
      true,
    );
  });

  it('defaults missing summary fields', () => {
    const result = interpretTaskStatus('SUCCESS', {});
    expect(result).toEqual({
      status: 'done',
      summary: {
        pagesCreated: 0,
        skipped: [],
        agentsMoved: 0,
        agentsMovePending: false,
      },
    });
  });

  it('maps FAILURE to failed', () => {
    expect(interpretTaskStatus('FAILURE', 'boom')).toEqual({
      status: 'failed',
      message: 'boom',
    });
  });

  it('treats other statuses as pending', () => {
    expect(interpretTaskStatus('PENDING', null)).toEqual({ status: 'pending' });
    expect(interpretTaskStatus('STARTED', null)).toEqual({ status: 'pending' });
  });
});

describe('pollTaskOnce', () => {
  it('returns the parsed summary on success', async () => {
    const getTaskStatus = vi.fn().mockResolvedValue(
      jsonResponse(200, {
        status: 'SUCCESS',
        result: { pages_created: 3, skipped: [] },
      }),
    );
    const result = await pollTaskOnce({ getTaskStatus }, 't-1', 'tok');
    expect(result).toEqual({
      status: 'done',
      summary: {
        pagesCreated: 3,
        skipped: [],
        agentsMoved: 0,
        agentsMovePending: false,
      },
    });
  });

  it('returns pending on a non-ok response', async () => {
    const getTaskStatus = vi.fn().mockResolvedValue(jsonResponse(503, {}));
    const result = await pollTaskOnce({ getTaskStatus }, 't-1', 'tok');
    expect(result).toEqual({ status: 'pending' });
  });
});

describe('canCopyToWiki', () => {
  it.each([
    ['the owner', { access: 'owner' as const }, true],
    ["a row with no access fields (the caller's own)", {}, true],
    [
      "a team's member",
      {
        access: 'editor' as const,
        origin: 'team' as const,
        team_role: 'editor' as const,
      },
      true,
    ],
    [
      'an editor of a shared source',
      { access: 'editor' as const, origin: 'shared' as const },
      false,
    ],
    [
      'a legacy shared row',
      {
        access: 'editor' as const,
        ownership: 'team' as const,
        team_access: 'editor' as const,
      },
      false,
    ],
    [
      'a team that received a share',
      { access: 'viewer' as const, origin: 'team_shared' as const },
      false,
    ],
  ])('%s: %s', (_, item, expected) => {
    expect(canCopyToWiki(item)).toBe(expected);
  });
});
