// Exercise the frame's picture queue without modifying the test page's browser APIs.
import pictures from '../../../docsgpt/file_viewer/frame_src/pictures.js?raw';

const open = new Function(
  'send',
  'revokeObjectURL',
  `const window = { devicePixelRatio: 1 };
  const URL = { revokeObjectURL };
  const HTMLCanvasElement = class {};
  const HTMLImageElement = class { get src() { return this.getAttribute("src"); } };
  const setAttribute = (image, name, value) => image.src = value;
  const pictureAddress = (pixels) => pixels;
  ${pictures}
  return { receivePixels, setSource, nameSvg, URL };`,
);

async function twoSizes() {
  const revoke = vi.fn();
  const send = vi.fn();
  const frame = open(send, revoke);
  const address = frame.nameSvg('<svg/>');
  const images = [40, 100].map((width) => {
    const image = {
      src: '',
      isConnected: true,
      getAttribute: () => image.src,
      getBoundingClientRect: () => ({ width, height: 20 }),
    };
    frame.setSource(image, address);
    return image;
  });
  await vi.advanceTimersByTimeAsync(20);
  const reply = async (width: number, pixels: string | null) => {
    const request = send.mock.calls.find(([, data]) => data.width === width);
    frame.receivePixels({ id: request![1].id, pixels });
    await vi.advanceTimersByTimeAsync(0);
  };
  return {
    images,
    reply,
    revoke,
    release: () => frame.URL.revokeObjectURL(address),
  };
}

describe('the same Office picture at two widths', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it.each([40, 100])(
    'uses the larger copy when %i replies first',
    async (width) => {
      const { images, reply, revoke } = await twoSizes();
      const order = width === 40 ? [40, 100] : [100, 40];
      for (const size of order) await reply(size, `blob:${size}`);
      expect(images.map((image) => image.src)).toEqual([
        'blob:100',
        'blob:100',
      ]);
      expect(revoke).toHaveBeenCalledExactlyOnceWith('blob:40');
    },
  );

  it('keeps the smaller copy when the larger one fails', async () => {
    const { images, reply, revoke, release } = await twoSizes();
    await reply(100, null);
    await reply(40, 'blob:40');
    expect(images.map((image) => image.src)).toEqual(['blob:40', 'blob:40']);
    expect(revoke).not.toHaveBeenCalled();
    release();
    await vi.advanceTimersByTimeAsync(0);
    expect(revoke).toHaveBeenCalledExactlyOnceWith('blob:40');
  });
});
