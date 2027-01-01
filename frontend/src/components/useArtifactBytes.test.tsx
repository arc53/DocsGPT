import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import {
  ARTIFACT_URL_ENVELOPE_MIME,
  type BytesPreviewMode,
  MAX_INLINE_TEXT_BYTES,
} from './artifactViewUtils';
import { useArtifactBytes } from './useArtifactBytes';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const storage = 'https://storage.example/file';
const envelope = () =>
  new Response(JSON.stringify({ success: true, url: storage }), {
    headers: { 'Content-Type': ARTIFACT_URL_ENVELOPE_MIME },
  });
const fetched = vi.fn<typeof fetch>();
let root: Root;
let container: HTMLElement;

function Preview({
  version,
  mode,
}: {
  version: number;
  mode: BytesPreviewMode;
}) {
  const state = useArtifactBytes('a1', version, mode, 'tok');
  return state.status === 'text' ? state.text : state.status;
}
const render = (version = 1, mode: BytesPreviewMode = 'text-plain') =>
  act(async () => root.render(<Preview version={version} mode={mode} />));

beforeEach(() => {
  container = document.createElement('div');
  root = createRoot(container);
  vi.stubGlobal('fetch', fetched);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  fetched.mockReset();
});

it('cancels both requests together without sending app headers to storage', async () => {
  fetched
    .mockResolvedValueOnce(envelope())
    .mockReturnValueOnce(new Promise(() => undefined));
  await render();
  const [url, init] = fetched.mock.calls[0];
  expect(url).toMatch(/\/artifacts\/a1\/download\?version=1&disposition=url$/);
  expect(init?.headers).toMatchObject({
    Authorization: 'Bearer tok',
    Accept: 'application/json',
  });
  const signal = init?.signal;
  expect(signal?.aborted).toBe(false);
  expect(fetched.mock.calls[1]).toEqual([storage, { signal }]);
  fetched.mockResolvedValueOnce(new Response('second'));
  await render(2);
  expect(signal?.aborted).toBe(true);
  expect(container.textContent).toBe('second');
});

it('does not follow a presigned URL received after close', async () => {
  let arrive!: (response: Response) => void;
  fetched.mockReturnValueOnce(new Promise((resolve) => (arrive = resolve)));
  await render();
  await act(async () => root.render(null));
  const response = envelope();
  const cancel = vi.spyOn(response.body!, 'cancel');
  await act(async () => arrive(response));
  expect(fetched).toHaveBeenCalledOnce();
  expect(cancel).toHaveBeenCalledOnce();
});

it('drops an unread error response without waiting for its body', async () => {
  const cancel = vi.fn();
  fetched.mockResolvedValueOnce(
    new Response(new ReadableStream({ cancel }), { status: 500 }),
  );
  await render();
  expect(cancel).toHaveBeenCalledOnce();
  expect(container.textContent).toBe('error');
});

it('reassembles split UTF-8 text without padding', async () => {
  const bytes = new TextEncoder().encode('a test 📄');
  fetched.mockResolvedValueOnce(
    new Response(
      new ReadableStream({
        start(controller) {
          controller.enqueue(bytes.subarray(0, 3));
          controller.enqueue(bytes.subarray(3, 8));
          controller.enqueue(bytes.subarray(8));
          controller.close();
        },
      }),
    ),
  );
  await render();
  expect(container.textContent).toBe('a test 📄');
});

it('counts bytes across text chunks up to and including the limit', async () => {
  const cancel = vi.fn();
  const chunk = new Uint8Array(MAX_INLINE_TEXT_BYTES);
  chunk.fill(97);
  fetched.mockResolvedValueOnce(new Response(chunk));
  await render();
  expect(container.textContent).toHaveLength(MAX_INLINE_TEXT_BYTES);
  fetched.mockResolvedValueOnce(
    new Response(
      new ReadableStream({
        start(controller) {
          controller.enqueue(chunk);
          controller.enqueue(new Uint8Array(1));
        },
        cancel,
      }),
    ),
  );
  await render(2, 'iframe-html');
  expect(cancel).toHaveBeenCalledOnce();
  expect(container.textContent).toBe('error');
});

it('stops a stalled image read and revokes only the URL it displayed', async () => {
  vi.useFakeTimers();
  const create = vi
    .spyOn(URL, 'createObjectURL')
    .mockReturnValue('blob:preview');
  const revoke = vi
    .spyOn(URL, 'revokeObjectURL')
    .mockImplementation(() => undefined);
  let finish!: (value: Blob) => void;
  const first = new Response('old');
  vi.spyOn(first, 'blob').mockReturnValue(
    new Promise((resolve) => (finish = resolve)),
  );
  fetched
    .mockResolvedValueOnce(first)
    .mockResolvedValueOnce(new Response('new'));
  await render(1, 'image');
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(fetched.mock.calls[0][1]?.signal?.aborted).toBe(true);
  expect(container.textContent).toBe('error');
  await render(2, 'image');
  await act(async () => finish(new Blob()));
  expect(container.textContent).toBe('image');
  expect(create).toHaveBeenCalledOnce();
  await act(async () => root.render(null));
  expect(revoke).toHaveBeenCalledExactlyOnceWith('blob:preview');
  expect(vi.getTimerCount()).toBe(0);
});
