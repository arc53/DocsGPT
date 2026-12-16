import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import apiClient from '../client';
import conversationService, {
  STEER_REQUEST_TIMEOUT_MS,
} from './conversationService';

vi.mock('../client', () => ({
  default: { post: vi.fn(), get: vi.fn() },
}));

describe('steerMessage', () => {
  beforeEach(() => vi.useFakeTimers());

  afterEach(() => {
    vi.useRealTimers();
    vi.mocked(apiClient.post).mockReset();
  });

  it('aborts a stalled request once the deadline passes', async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(apiClient.post).mockImplementation(
      (_url, _data, _token, _headers, providedSignal) => {
        signal = providedSignal;
        return new Promise((_resolve, reject) => {
          providedSignal?.addEventListener('abort', () =>
            reject(Object.assign(new Error('Aborted'), { name: 'AbortError' })),
          );
        });
      },
    );
    const pending = conversationService.steerMessage(
      'm1',
      'use blue',
      'tok',
      's1',
    );
    const settled = expect(pending).rejects.toMatchObject({
      name: 'AbortError',
    });
    expect(apiClient.post).toHaveBeenCalledWith(
      '/api/messages/m1/steer',
      { instruction: 'use blue', steering_id: 's1' },
      'tok',
      {},
      expect.any(AbortSignal),
    );
    expect(signal?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(STEER_REQUEST_TIMEOUT_MS);
    expect(signal?.aborted).toBe(true);
    await settled;
  });

  it('clears its deadline as soon as the request settles', async () => {
    vi.mocked(apiClient.post).mockResolvedValue(
      Response.json({ success: true }, { status: 202 }),
    );
    await expect(
      conversationService.steerMessage('m1', 'hi', null),
    ).resolves.toBeInstanceOf(Response);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('reads the refusal body under the deadline', async () => {
    vi.mocked(apiClient.post).mockResolvedValue(
      Response.json(
        { success: false, message: 'No.', code: 'steering_closed' },
        { status: 409 },
      ),
    );
    await expect(
      conversationService.steerMessage('m1', 'hi', null),
    ).resolves.toEqual({ ok: false, code: 'steering_closed', reason: 'No.' });
    expect(vi.getTimerCount()).toBe(0);
  });

  it.each([500, 502, 503])(
    'reports acceptance unknown on a %s, even with a readable body',
    async (status) => {
      vi.mocked(apiClient.post).mockResolvedValue(
        Response.json(
          {
            success: false,
            message: 'Steering is unavailable right now',
            code: 'steering_unavailable',
          },
          { status },
        ),
      );
      await expect(
        conversationService.steerMessage('m1', 'hi', null),
      ).rejects.toMatchObject({ name: 'AbortError' });
      expect(vi.getTimerCount()).toBe(0);
    },
  );

  it('bounds a refusal body that never resolves and keeps the refusal', async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(apiClient.post).mockImplementation(
      (_url, _data, _token, _headers, providedSignal) => {
        signal = providedSignal;
        return Promise.resolve({
          ok: false,
          status: 409,
          json: () => new Promise(() => {}),
        } as unknown as Response);
      },
    );
    const pending = conversationService.steerMessage('m1', 'hi', null);
    const settled = expect(pending).resolves.toEqual({ ok: false });
    // Headers arrived: the refusal stands even though its body stalls.
    await vi.advanceTimersByTimeAsync(STEER_REQUEST_TIMEOUT_MS);
    expect(signal?.aborted).toBe(true);
    await settled;
    expect(vi.getTimerCount()).toBe(0);
  });
});
