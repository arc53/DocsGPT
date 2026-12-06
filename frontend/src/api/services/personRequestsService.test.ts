import { afterEach, describe, expect, it, vi } from 'vitest';

import apiClient from '../client';
import personRequestsService, {
  PersonRequestError,
} from './personRequestsService';

afterEach(() => vi.restoreAllMocks());

const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

const rejection = (request: Promise<unknown>) =>
  request.then(
    (value) => {
      throw new Error(`resolved with ${JSON.stringify(value)}`);
    },
    (reason: unknown) => reason as PersonRequestError,
  );

const DETAIL = { id: 'r1', status: 'open', title: 'Approve refund' };

describe('personRequestsService', () => {
  it('reads a request', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue(response(DETAIL));
    await expect(personRequestsService.get('r1', 'tok')).resolves.toEqual(
      DETAIL,
    );
    expect(get).toHaveBeenCalledWith('/api/person_requests/r1', 'tok');
  });

  it('answers with the handle, a trimmed comment and the details', async () => {
    const post = vi
      .spyOn(apiClient, 'post')
      .mockResolvedValue(
        response({ success: true, request: { ...DETAIL, status: 'answered' } }),
      );
    const detail = await personRequestsService.answer(
      'r1',
      { answer: 'approve', comment: '  ok  ', field_values: { amount: '5' } },
      'tok',
    );
    expect(detail.status).toBe('answered');
    expect(post).toHaveBeenCalledWith(
      '/api/person_requests/r1/answer',
      { answer: 'approve', comment: 'ok', field_values: { amount: '5' } },
      'tok',
    );
  });

  it('leaves out an empty comment', async () => {
    const post = vi
      .spyOn(apiClient, 'post')
      .mockResolvedValue(response({ success: true, request: DETAIL }));
    await personRequestsService.answer(
      'r1',
      { answer: 'reject', comment: '   ' },
      'tok',
    );
    expect(post.mock.calls[0][1]).toEqual({ answer: 'reject' });
  });

  it('rejects a late answer with its code and who answered first', async () => {
    vi.spyOn(apiClient, 'post').mockResolvedValue(
      response(
        {
          success: false,
          error: 'already_answered',
          message: 'Someone answered this request first.',
          request: { ...DETAIL, status: 'answered' },
        },
        409,
      ),
    );
    const err = await rejection(
      personRequestsService.answer('r1', { answer: 'approve' }, 'tok'),
    );
    expect(err).toBeInstanceOf(PersonRequestError);
    expect(err.status).toBe(409);
    expect(err.code).toBe('already_answered');
    expect(err.request?.status).toBe('answered');
  });

  it('carries the field errors of a refused answer', async () => {
    vi.spyOn(apiClient, 'post').mockResolvedValue(
      response(
        {
          success: false,
          error: 'bad_field_values',
          errors: ['Refund amount must be a number'],
          request: DETAIL,
        },
        400,
      ),
    );
    const err = await rejection(
      personRequestsService.answer('r1', { answer: 'approve' }, 'tok'),
    );
    expect(err.code).toBe('bad_field_values');
    expect(err.fieldErrors).toEqual(['Refund amount must be a number']);
  });

  it('rejects a request it cannot read as not found', async () => {
    vi.spyOn(apiClient, 'get').mockResolvedValue(
      response({ success: false, error: 'not_found' }, 404),
    );
    const err = await rejection(personRequestsService.get('r9', 'tok'));
    expect(err.code).toBe('not_found');
    expect(err.request).toBeUndefined();
  });

  it('cancels a request', async () => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue(
      response({
        success: true,
        request: { ...DETAIL, status: 'cancelled' },
      }),
    );
    const detail = await personRequestsService.cancel('r1', 'tok');
    expect(detail.status).toBe('cancelled');
    expect(post).toHaveBeenCalledWith(
      '/api/person_requests/r1/cancel',
      {},
      'tok',
    );
  });
});
