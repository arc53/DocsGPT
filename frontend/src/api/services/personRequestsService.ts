import type {
  AnswerBody,
  PersonRequest,
  RequestErrorCode,
} from '../../personRequests/types';
import apiClient from '../client';
import endpoints from '../endpoints';
import { ApiError, readRefusal, requestFailed } from './apiError';

/**
 * A refused request call. `code` is the server's error code (CONTRACT §12),
 * `request` the request as the caller may now see it (sent with every
 * refusal but 401, 404 and 500: a late answer learns who answered first),
 * `fieldErrors` what `bad_field_values` found.
 */
export class PersonRequestError extends ApiError {
  request?: PersonRequest;
  fieldErrors: string[];

  constructor(
    status: number,
    message: string,
    code?: string,
    body?: Record<string, unknown>,
  ) {
    super(status, message, code, body);
    this.name = 'PersonRequestError';
    const request = body?.request;
    this.request =
      request && typeof request === 'object'
        ? (request as PersonRequest)
        : undefined;
    this.fieldErrors = Array.isArray(body?.errors)
      ? (body.errors as unknown[]).map(String)
      : [];
  }

  /** The server's code, or `internal_error` when it sent none. */
  get errorCode(): RequestErrorCode {
    return (this.code as RequestErrorCode | undefined) ?? 'internal_error';
  }
}

const refused = async (r: Response): Promise<PersonRequestError> => {
  const { code, message, body } = await readRefusal(r);
  return new PersonRequestError(
    r.status,
    message ?? requestFailed(r.status),
    code,
    body,
  );
};

/** The detail of a successful answer or cancel (`{success, request}`). */
const settled = async (r: Response): Promise<PersonRequest> => {
  if (!r.ok) throw await refused(r);
  const body = (await r.json()) as { request: PersonRequest };
  return body.request;
};

/**
 * The requests runs make of people: read one, answer it, or (its starter)
 * cancel it. Reading does not depend on the active workspace: a request
 * from another workspace opens as well.
 */
const personRequestsService = {
  /** One request as the caller sees it; 404 (`not_found`) when it isn't theirs to see. */
  get: async (id: string, token: string | null): Promise<PersonRequest> => {
    const r = (await apiClient.get(
      endpoints.USER.PERSON_REQUEST(id),
      token,
    )) as Response;
    if (!r.ok) throw await refused(r);
    return (await r.json()) as PersonRequest;
  },

  /**
   * Answer a request; the first answer wins. A blank comment is left out, as
   * the server would drop it.
   */
  answer: async (
    id: string,
    { answer, comment, field_values }: AnswerBody,
    token: string | null,
  ): Promise<PersonRequest> => {
    const body: AnswerBody = { answer };
    const trimmed = comment?.trim();
    if (trimmed) body.comment = trimmed;
    if (field_values && Object.keys(field_values).length)
      body.field_values = field_values;
    return settled(
      (await apiClient.post(
        endpoints.USER.PERSON_REQUEST_ANSWER(id),
        body,
        token,
      )) as Response,
    );
  },

  /** Cancel a request the caller's run made; the run ends as cancelled. */
  cancel: async (id: string, token: string | null): Promise<PersonRequest> =>
    settled(
      (await apiClient.post(
        endpoints.USER.PERSON_REQUEST_CANCEL(id),
        {},
        token,
      )) as Response,
    ),
};

export default personRequestsService;
