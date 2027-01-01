// Exercise the frame's draw queue with a PDF.js that can fail on demand.
import fit from '../../../docsgpt/file_viewer/frame_src/fit.js?raw';
import pdf from '../../../docsgpt/file_viewer/frame_src/pdf.js?raw';

const open = new Function(
  'box',
  'pdfjsLib',
  'tell',
  `const window = { pdfjsLib, FontFace: class {}, devicePixelRatio: 1 };
  const workersFrom = () => () => new EventTarget();
  const runScript = () => {};
  const scriptAddress = () => '';
  const afterPaint = (act) => act();
  ${fit}
  ${pdf}
  return openPdf(box, { fit: 'page', theme: { colors: {} } }, null, tell);`,
);

async function preview(render: (number: number) => Promise<void>) {
  const box = document.createElement('div');
  Object.defineProperties(box, {
    clientWidth: { value: 600 },
    clientHeight: { value: 760 },
  });
  const tell = { drawn: vi.fn(), failed: vi.fn(), state: vi.fn() };
  const file = {
    numPages: 2,
    getPage: async (number: number) => ({
      getViewport: () => ({ width: 600, height: 800 }),
      render: () => ({ promise: render(number) }),
      getTextContent: async () => ({ items: [] }),
      getAnnotations: async () => [],
    }),
  };
  await open(
    box,
    {
      GlobalWorkerOptions: {},
      getDocument: () => ({ promise: Promise.resolve(file) }),
      TextLayer: class {
        render() {}
      },
    },
    tell,
  );
  await vi.advanceTimersByTimeAsync(10);
  return { box, tell };
}

describe('PDF rendering', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it.each([1, 2])('offers the download if page %i fails', async (failed) => {
    const { tell } = await preview(async (number) => {
      if (number === failed) throw new Error('Could not draw page');
    });
    expect(tell.failed).toHaveBeenCalledExactlyOnceWith('damaged');
    expect(tell.drawn).toHaveBeenCalledTimes(failed === 1 ? 0 : 1);
  });

  it('draws a cancelled page again without reporting a failure', async () => {
    const render = vi.fn().mockResolvedValue(undefined);
    render.mockRejectedValueOnce({ name: 'RenderingCancelledException' });
    const { box, tell } = await preview(render);
    expect(tell.failed).not.toHaveBeenCalled();
    expect(tell.drawn).toHaveBeenCalledOnce();
    expect(box.querySelectorAll('canvas')).toHaveLength(2);
    expect(render.mock.calls).toEqual([[1], [1], [2]]);
  });
});
