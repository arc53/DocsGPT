import { afterEach, describe, expect, it, vi } from 'vitest';

import apiClient from '../client';
import activityService from './activityService';

afterEach(() => vi.restoreAllMocks());

describe('activityService.planned', () => {
  it("sends the viewer's time zone, which the server splits days in", async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ events: [] }),
    } as unknown as Response);
    await activityService.planned(
      new Date('2030-03-04T00:00:00Z'),
      new Date('2030-03-11T00:00:00Z'),
      't',
    );
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    expect(get.mock.calls[0][0]).toContain(`tz=${encodeURIComponent(zone)}`);
  });
});

describe('activityService across workspaces', () => {
  const answer = (body: unknown, ok = true) =>
    ({
      ok,
      status: ok ? 200 : 500,
      json: async () => body,
    }) as unknown as Response;

  it('reads the counts of every workspace', async () => {
    const counts = {
      workspaces: { personal: { requests: 1, turns: 0, total: 1 } },
      total: 1,
    };
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue(answer(counts));
    await expect(activityService.needsYouCounts('t')).resolves.toEqual(counts);
    expect(get).toHaveBeenCalledWith('/api/activity/needs_you_counts', 't');
  });

  it('reads the rows of every workspace', async () => {
    const get = vi
      .spyOn(apiClient, 'get')
      .mockResolvedValue(answer({ items: [] }));
    await expect(activityService.waitingForYou('t')).resolves.toEqual({
      items: [],
    });
    expect(get).toHaveBeenCalledWith('/api/activity/waiting_for_you', 't');
  });

  it('throws on a failed answer', async () => {
    vi.spyOn(apiClient, 'get').mockResolvedValue(answer({}, false));
    await expect(activityService.waitingForYou('t')).rejects.toThrow();
    await expect(activityService.needsYouCounts('t')).rejects.toThrow();
  });
});
