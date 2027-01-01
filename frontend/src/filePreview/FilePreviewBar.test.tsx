import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, params: object = {}) =>
      [key, ...Object.values(params)].join(' '),
  }),
}));

import { TooltipProvider } from '@/components/ui/tooltip';

import type { FileState } from './fileHost';
import FilePreviewBar from './FilePreviewBar';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const page: FileState = {
  place: { at: 1, count: 2 },
  sheets: null,
  zoom: { percent: 74.6, fit: 'page', canFitText: true },
};
const book = (current: string, names = ['Summary', 'Costs', 'P&L']) => ({
  place: null,
  sheets: names.map((name) => ({ id: name, name, current: name === current })),
  zoom: { percent: 100, fit: null, canFitText: false },
});

const onZoom = vi.fn();
const onSheet = vi.fn();
let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  onZoom.mockReset();
  onSheet.mockReset();
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const show = (
  kind: 'docx' | 'pdf' | 'pptx' | 'xlsx',
  state: FileState,
  isPhone = false,
) =>
  act(async () =>
    root.render(
      <TooltipProvider>
        <FilePreviewBar
          kind={kind}
          state={state}
          isPhone={isPhone}
          fileId="file"
          onZoom={onZoom}
          onSheet={onSheet}
        />
      </TooltipProvider>,
    ),
  );
const button = (label: string) =>
  container.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
const tabs = () => [
  ...container.querySelectorAll<HTMLButtonElement>('[role="tab"]'),
];
const isShown = (tab: Element) => tab.getAttribute('aria-selected') === 'true';
const press = (target: Element, key: string) =>
  act(async () => {
    target.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
    // Radix moves the focus a moment later.
    await new Promise((done) => setTimeout(done));
  });

describe('FilePreviewBar', () => {
  it('says which page is in view, and which slide', async () => {
    await show('docx', page);
    expect(container.textContent).toContain('pagination.pageOf 1 2');
    expect(container.textContent).toContain('75%');
    await show('pptx', page);
    expect(container.textContent).toContain(
      'components.artifact.file.slide 1 2',
    );
  });

  it('announces the PDF limit and keeps pagination within the preview', async () => {
    const place = { at: 5000, count: 5000 };
    await show('pdf', { ...page, place, originalCount: 5100 }, true);
    expect(container.querySelector('[role="status"]')?.textContent).toBe(
      'components.artifact.file.pagesLimited 5000 5100',
    );
    expect(container.textContent).toContain('pagination.pageOf 5000 5000');
    expect(button('agents.workflow.zoomIn')).not.toBeNull();
    await show('pdf', { ...page, place }, true);
    expect(container.querySelector('[role="status"]')).toBeNull();
  });

  it('keeps the sheet limit outside the scrolling tabs', async () => {
    await show('xlsx', { ...book('Summary'), originalCount: 1001 });
    expect(container.querySelector('[role="status"]')?.textContent).toBe(
      'components.artifact.file.sheetsLimited 3 1001',
    );
    expect(
      container.querySelector('[role="tablist"] [role="status"]'),
    ).toBeNull();
    expect(tabs().map(isShown)).toEqual([true, false, false]);
  });

  it('zooms', async () => {
    await show('docx', page);
    await act(async () => button('agents.workflow.zoomIn')!.click());
    await act(async () => button('agents.workflow.zoomOut')!.click());
    await act(async () => button('components.artifact.file.fitWidth')!.click());
    expect(onZoom.mock.calls).toEqual([['in'], ['out'], ['page']]);
  });

  it('switches between the text and the whole page on a phone', async () => {
    await show('docx', page, true);
    await act(async () => button('components.artifact.file.fitText')!.click());
    expect(onZoom).toHaveBeenLastCalledWith('text');
    await show('docx', { ...page, zoom: { ...page.zoom, fit: 'text' } }, true);
    await act(async () => button('components.artifact.file.showPage')!.click());
    expect(onZoom).toHaveBeenLastCalledWith('page');
  });

  it('only fits the width when there is no text to fit', async () => {
    const scan = { ...page, zoom: { ...page.zoom, canFitText: false } };
    await show('pdf', scan, true);
    expect(button('components.artifact.file.fitWidth')).not.toBeNull();
    await show('pptx', page, true);
    expect(button('components.artifact.file.fitWidth')).not.toBeNull();
  });

  it('has the sheets of a workbook as tabs, and nothing to fit', async () => {
    await show('xlsx', book('Costs'));
    expect(tabs().map((tab) => tab.textContent)).toEqual([
      'Summary',
      'Costs',
      'P&L',
    ]);
    expect(tabs().map(isShown)).toEqual([false, true, false]);
    expect(tabs()[1].getAttribute('aria-controls')).toBe('file');
    expect(
      container.querySelector('[role="tablist"]')?.getAttribute('aria-label'),
    ).toBe('components.artifact.file.sheets');
    expect(button('components.artifact.file.fitWidth')).toBeNull();
  });

  // The frame says a moment later that it has switched.
  it('shows the picked sheet at once and asks for it once', async () => {
    await show('xlsx', book('Summary'));
    await act(async () => {
      tabs()[2].dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    });
    await act(async () => tabs()[2].focus());
    expect(isShown(tabs()[2])).toBe(true);
    expect(onSheet.mock.calls).toEqual([['P&L']]);
    await show('xlsx', book('Costs'));
    expect(isShown(tabs()[1])).toBe(true);
  });

  it('goes through the sheets with the arrows, Home and End', async () => {
    await show('xlsx', book('Summary'));
    await act(async () => tabs()[0].focus());
    await press(tabs()[0], 'ArrowRight');
    expect(onSheet).toHaveBeenLastCalledWith('Costs');
    await press(tabs()[1], 'End');
    expect(onSheet).toHaveBeenLastCalledWith('P&L');
    await press(tabs()[2], 'Home');
    expect(onSheet).toHaveBeenLastCalledWith('Summary');
  });
});
