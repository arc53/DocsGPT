import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

import userService from '../api/services/userService';
import { TooltipProvider } from '../components/ui/tooltip';
import S3SkippedNotice from './S3SkippedNotice';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: Record<string, unknown>) =>
      options ? key + JSON.stringify(options) : key,
  }),
}));
vi.mock('react-redux', () => ({
  useSelector: () => 'tok',
}));
vi.mock('../api/services/userService', () => ({
  default: { getS3Skipped: vi.fn(), removeS3Copy: vi.fn() },
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const path = 'Reports/R&D "<2025>".md';
const retained = {
  path,
  retained: true,
  reason: 'file_too_big',
  limit: 1024 * 1024,
  revision: 'v1',
};
const skipped = { path: 'new.json', retained: false, reason: 'excluded_type' };
const summary = { files: 2, retained: 1 };
const response = (data: Record<string, unknown>, ok = true) =>
  ({ ok, json: async () => data }) as Response;
const listing = response({
  success: true,
  files: [retained, skipped],
  retained: 1,
  total: 2,
});
const key = 'settings.sources.s3Skipped';
const get = vi.mocked(userService.getS3Skipped);
const remove = vi.mocked(userService.removeS3Copy);
const changed = vi.fn();
let root: Root;
let container: HTMLDivElement;

beforeEach(() => {
  vi.resetAllMocks();
  get.mockResolvedValue(listing);
  remove.mockResolvedValue(response({ success: true }));
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const render = async (canEdit = true) => {
  await act(async () => {
    root.render(
      <TooltipProvider>
        <S3SkippedNotice
          sourceId="src"
          canEdit={canEdit}
          summary={summary}
          onChanged={changed}
        />
      </TooltipProvider>,
    );
  });
};
const buttons = (text: string) =>
  Array.from(document.querySelectorAll('button')).filter(
    (button) => button.textContent === text,
  );
const click = (text: string) => act(async () => buttons(text)[0].click());

describe('skipped S3 files', () => {
  it('names new exclusions and potentially stale copies, with no removal action for viewers', async () => {
    await render(false);
    expect(container.textContent).toContain(path);
    expect(container.textContent).toContain('new.json');
    expect(container.textContent).toContain('1 MB');
    expect(container.textContent).toContain(key + '.excludedType');
    expect(container.textContent).toContain(key + '.searchable');
    expect(container.textContent).toContain(key + '.notIndexed');
    expect(buttons(key + '.remove')).toHaveLength(0);
  });

  it.each([
    ['no_text', 'noText'],
    ['undecodable', 'undecodable'],
    ['image_ocr_off', 'imageOcrOff'],
  ])('explains a %s skip without naming a size limit', async (reason, text) => {
    get.mockResolvedValue(
      response({
        success: true,
        files: [{ path: 'blank.py', retained: false, reason }],
        retained: 0,
        total: 1,
      }),
    );
    await render();
    expect(container.textContent).toContain(
      `blank.py ${key}.${text} ${key}.notIndexed`,
    );
    expect(container.textContent).not.toContain(key + '.tooLarge');
  });

  it('confirms the exact retained copy and never removes the new exclusion', async () => {
    await render();
    expect(buttons(key + '.remove')).toHaveLength(1);
    await click(key + '.remove');
    expect(document.querySelector('[role=dialog]')?.textContent).toContain(
      key + '.consequence',
    );
    expect(document.querySelector('[role=dialog]')?.textContent).toContain(
      'Reports/R&D',
    );
    expect(remove).not.toHaveBeenCalled();
    await click('cancel');
    expect(remove).not.toHaveBeenCalled();
    await click(key + '.remove');
    get.mockResolvedValue(
      response({
        success: true,
        files: [skipped, { ...retained, retained: false }],
        retained: 0,
        total: 2,
      }),
    );
    await click('actions.remove');
    expect(remove).toHaveBeenCalledWith('src', { path, revision: 'v1' }, 'tok');
    expect(changed).toHaveBeenCalledOnce();
    expect(buttons(key + '.remove')).toHaveLength(0);
    expect(container.textContent).not.toContain(key + '.searchable');
  });

  it('keeps the confirmation open on failure and never confirms a newer revision automatically', async () => {
    await render();
    remove.mockResolvedValue(response({ code: 'stale_copy' }, false));
    await click(key + '.remove');
    await click('actions.remove');
    expect(document.querySelector('[role=dialog]')?.textContent).toContain(
      key + '.changed',
    );
    expect(remove).toHaveBeenCalledOnce();
    expect(changed).not.toHaveBeenCalled();
  });

  it('keeps the warning visible when the list cannot load and allows a retry', async () => {
    get.mockRejectedValueOnce(new Error('offline'));
    await render();
    expect(container.textContent).toContain(key + '.searchable');
    expect(container.textContent).toContain(key + '.loadFailed');
    await click('actions.retry');
    expect(container.textContent).toContain(path);
  });

  it('loads more names from the server without offering to remove a new file', async () => {
    get
      .mockResolvedValueOnce(
        response({
          success: true,
          files: [retained],
          retained: 1,
          total: 6,
        }),
      )
      .mockResolvedValueOnce(
        response({
          success: true,
          files: [skipped],
          retained: 1,
          total: 6,
        }),
      );
    await render();
    await click('2');
    expect(get).toHaveBeenLastCalledWith(
      'src',
      2,
      5,
      'tok',
      expect.any(AbortSignal),
    );
    expect(container.textContent).toContain('new.json');
    expect(container.textContent).not.toContain(path);
    expect(buttons(key + '.remove')).toHaveLength(0);
  });

  it('does not show an obsolete warning when a newer sync cleared the last skip', async () => {
    get.mockResolvedValueOnce(
      response({
        success: true,
        files: [],
        retained: 0,
        total: 0,
      }),
    );
    await render();
    expect(container.querySelector('[role="note"]')).toBeNull();
    expect(changed).toHaveBeenCalledOnce();
  });
});
