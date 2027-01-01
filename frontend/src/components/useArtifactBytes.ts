import { useEffect, useState } from 'react';

import userService from '../api/services/userService';
import {
  type BytesPreviewMode,
  MAX_INLINE_TEXT_BYTES,
  readPresignedUrlEnvelope,
} from './artifactViewUtils';

type BytesState =
  | { status: 'loading' }
  | { status: 'error' }
  | { status: 'text'; text: string }
  | { status: 'image'; url: string };

const PREVIEW_TIMEOUT_MS = 60_000;

/** Bound the whole read, even if the transport ignores cancellation. */
export async function withPreviewTimeout<T>(
  read: (signal: AbortSignal) => Promise<T>,
  until: AbortSignal,
): Promise<T> {
  until.throwIfAborted();
  const controller = new AbortController();
  const { signal } = controller;
  const stop = () => controller.abort();
  until.addEventListener('abort', stop);
  const timer = setTimeout(stop, PREVIEW_TIMEOUT_MS);
  try {
    const stopped = new Promise<never>((_, reject) => {
      signal.onabort = () => reject(signal.reason);
    });
    return await Promise.race([read(signal), stopped]);
  } finally {
    clearTimeout(timer);
    until.removeEventListener('abort', stop);
    signal.onabort = null;
  }
}

function checkDownload(response: Response, signal?: AbortSignal) {
  if (response.ok && !signal?.aborted) return;
  void response.body?.cancel().catch(() => undefined);
  signal?.throwIfAborted();
  throw new Error('download failed');
}

/**
 * The response with a version's bytes. Under URL_STRATEGY=s3 the endpoint
 * answers with a presigned URL, and the bytes come from there: a bucket without
 * a CORS grant for the app origin blocks that read. The backend strategy
 * streams them itself. Rejects when either says no.
 */
export async function fetchArtifactBytes(
  artifactId: string,
  version: number,
  token: string | null,
  signal?: AbortSignal,
): Promise<Response> {
  const response = await userService.downloadArtifact(
    artifactId,
    token,
    version,
    'url',
    signal,
  );
  checkDownload(response, signal);
  const presignedUrl = await readPresignedUrlEnvelope(response);
  signal?.throwIfAborted();
  if (!presignedUrl) return response;
  const bytesResponse = await fetch(presignedUrl, { signal });
  checkDownload(bytesResponse, signal);
  return bytesResponse;
}

/**
 * Null means the file is too large. Content-Length can be absent or describe
 * compressed bytes, so count the bytes the viewer will actually receive.
 */
export async function readBoundedBytes(
  response: Response,
  limit: number,
  signal: AbortSignal,
): Promise<ArrayBuffer | null> {
  signal.throwIfAborted();
  const { body } = response;
  if (Number(response.headers.get('Content-Length')) > limit) {
    void body?.cancel().catch(() => undefined);
    return null;
  }
  if (!body?.getReader) {
    const bytes = await response.arrayBuffer();
    signal.throwIfAborted();
    return bytes.byteLength > limit ? null : bytes;
  }

  const reader = body.getReader();
  // The underlying source can take arbitrarily long to acknowledge cancel.
  const cancel = () => void reader.cancel().catch(() => undefined);
  signal.addEventListener('abort', cancel);
  try {
    // Keep memory bounded even when the body arrives in many tiny chunks.
    let bytes = new Uint8Array(0);
    let size = 0;
    for (;;) {
      const { done, value } = await reader.read();
      signal.throwIfAborted();
      if (done) break;
      const end = size + value.byteLength;
      if (end > limit) {
        cancel();
        return null;
      }
      if (end > bytes.length) {
        const capacity = Math.min(limit, Math.max(end, bytes.length * 2));
        const larger = new Uint8Array(capacity);
        larger.set(bytes);
        bytes = larger;
      }
      bytes.set(value, size);
      size = end;
    }
    return size === bytes.length ? bytes.buffer : bytes.buffer.slice(0, size);
  } finally {
    signal.removeEventListener('abort', cancel);
    reader.releaseLock();
  }
}

/**
 * Fetch a version's downloadable bytes via the authed download endpoint and
 * expose them for inline preview. Version-aware: refetches whenever the
 * artifact id, version, or mode changes, and cancels stale requests. Images
 * are exposed as a blob object URL that is revoked on cleanup/version change;
 * text/markup is read as a string and bounded by {@link MAX_INLINE_TEXT_BYTES}.
 *
 * On any fetch/size failure the state becomes `error` so the caller can fall
 * back to the download card. The returned object URL must NOT be revoked by the
 * caller; this hook owns its lifecycle.
 */
export function useArtifactBytes(
  artifactId: string,
  version: number,
  mode: BytesPreviewMode,
  token: string | null,
): BytesState {
  const [state, setState] = useState<BytesState>({ status: 'loading' });

  useEffect(() => {
    if (mode === 'card') {
      setState({ status: 'error' });
      return;
    }

    const left = new AbortController();
    let url: string | undefined;
    setState({ status: 'loading' });

    withPreviewTimeout(async (signal) => {
      const response = await fetchArtifactBytes(
        artifactId,
        version,
        token,
        signal,
      );
      if (mode === 'image') return response.blob();
      const bytes = await readBoundedBytes(
        response,
        MAX_INLINE_TEXT_BYTES,
        signal,
      );
      if (!bytes) throw new Error('too large');
      return new TextDecoder().decode(bytes);
    }, left.signal)
      .then((content) => {
        if (left.signal.aborted) return;
        if (typeof content === 'string') {
          setState({ status: 'text', text: content });
        } else {
          url = URL.createObjectURL(content);
          setState({ status: 'image', url });
        }
      })
      .catch(() => {
        if (!left.signal.aborted) setState({ status: 'error' });
      });

    return () => {
      left.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [artifactId, version, mode, token]);

  return state;
}
