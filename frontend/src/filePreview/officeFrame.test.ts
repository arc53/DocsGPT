// office-engine publishes zoom changes after rendering. Keep its snapshot
// behind the controls to exercise several steps in a single render.
import fit from '../../../docsgpt/file_viewer/frame_src/fit.js?raw';
import office from '../../../docsgpt/file_viewer/frame_src/office.js?raw';

const open = new Function(
  'box',
  'controller',
  'kind',
  `const window = { OfficeEngine: { mount: () => ({ controller }) } };
  const addEventListener = () => {};
  const fontsOf = () => [];
  const workersFrom = () => {};
  const runScript = () => {};
  const afterPaint = (act) => act();
  const picturesArePainted = () => Promise.resolve();
  const paintPictures = () => {};
  const clickOn = (tab) => tab.click();
  ${fit}
  ${office}
  return openOffice(box, { kind, theme: {} }, () => {}, { state() {}, drawn() {} });`,
);

async function preview(kind: 'docx' | 'xlsx', contents: string) {
  const box = document.createElement('div');
  box.innerHTML = contents;
  let effective = 1;
  const controller = {
    setZoom: vi.fn(),
    snapshot: () => ({ zoom: { value: effective, effective } }),
    subscribe: vi.fn(),
  };
  const view = await open(box, controller, kind);
  const report = (zoom: number) => {
    effective = zoom;
    controller.subscribe.mock.calls[0][0]();
  };
  return { view, report, setZoom: controller.setZoom };
}

describe('Office zoom', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it('counts every step until the viewer reports the requested zoom', async () => {
    const { view, report, setZoom } = await preview(
      'docx',
      `<div class="de-scroll"><div class="de-pages">
        <div class="de-page"><p data-setup='{"w":800,"h":600}'>Report</p></div>
      </div></div>`,
    );

    view.zoom('in');
    view.zoom('in');
    expect(setZoom).toHaveBeenLastCalledWith(1.55);
    report(1.25); // The first step is visible, the second is still pending.
    view.zoom('in');
    expect(setZoom).toHaveBeenLastCalledWith(1.95);
    report(1.95);
    report(1); // A fresh zoom from the viewer is now the starting point.
    view.zoom('out');
    view.zoom('out');
    expect(setZoom).toHaveBeenLastCalledWith(0.65);
    view.zoom('page');
    report(0.75);
    view.zoom('in');
    expect(setZoom).toHaveBeenLastCalledWith(0.95);
  });

  it('leaves any pending steps with the old sheet', async () => {
    const { view, report, setZoom } = await preview(
      'xlsx',
      `<div class="de-grid"></div><div class="de-tabs">
        <button role="tab">Costs</button><button role="tab">Income</button>
      </div>`,
    );
    view.zoom('in');
    view.openSheet('1');
    report(0.5);
    view.zoom('in');
    expect(setZoom).toHaveBeenLastCalledWith(0.65);
  });
});
