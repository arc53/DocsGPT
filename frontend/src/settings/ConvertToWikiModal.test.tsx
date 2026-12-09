import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) =>
    selector({ preference: { token: 'token' } }),
}));
const t = vi.fn<(key: string, options?: unknown) => string>((key) => key);
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (...args: [string, unknown?]) => t(...args),
    i18n: { language: 'en' },
  }),
}));
const convertToWiki = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    convertToWiki: (...args: unknown[]) => convertToWiki(...args),
    getTaskStatus: vi.fn(),
  },
}));

import type { Doc } from '../models/misc';
import ConvertToWikiModal from './ConvertToWikiModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const MOVE_AGENTS = 'settings.sources.wiki.convert.moveAgents.label';
const CONFIRM = 'settings.sources.wiki.convert.confirm';

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  convertToWiki.mockReset();
  t.mockClear();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  document.body.innerHTML = '';
});

const render = async (
  doc: Partial<Doc>,
  modalState: 'ACTIVE' | 'INACTIVE' = 'ACTIVE',
) => {
  await act(async () => {
    root.render(
      <ConvertToWikiModal
        modalState={modalState}
        setModalState={() => undefined}
        document={{ id: 'src-1', name: 'Notes', ...doc } as Doc}
        onConverted={() => undefined}
      />,
    );
  });
};

const confirm = async () => {
  const button = Array.from(document.querySelectorAll('button')).find(
    (b) => b.textContent === CONFIRM,
  );
  await act(async () => {
    button?.click();
  });
};

describe('ConvertToWikiModal', () => {
  it('offers to move agents to the copy of a source with files', async () => {
    await render({ blank: false });
    const text = document.body.textContent;
    expect(text).toContain('settings.sources.wiki.convert.intro');
    expect(text).toContain('settings.sources.wiki.convert.costOriginal');
    expect(text).toContain(MOVE_AGENTS);
  });

  it('converts a blank source in place: no copy, no kept original, no agents to move', async () => {
    // A shared editor of a blank source is offered the conversion, and the
    // server refuses them move_agents, so the switch would turn it into a 403.
    convertToWiki.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ success: true, converted: false, enabled: true }),
    });
    await render({ blank: true, access: 'editor' } as Partial<Doc>);
    const text = document.body.textContent;
    expect(text).toContain('settings.sources.wiki.convert.introInPlace');
    expect(text).not.toContain('settings.sources.wiki.convert.costOriginal');
    expect(text).not.toContain('settings.sources.wiki.convert.costReparse');
    expect(text).not.toContain(MOVE_AGENTS);

    await confirm();
    expect(convertToWiki).toHaveBeenCalledWith(
      'src-1',
      'token',
      expect.objectContaining({ moveAgents: false }),
    );
  });

  it('sends one idempotency key per opening, so a repeat reuses the copy', async () => {
    convertToWiki.mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => ({ success: false }),
    });
    const keyOfCall = (n: number) =>
      (convertToWiki.mock.calls[n][2] as { idempotencyKey?: string })
        .idempotencyKey;

    await render({ blank: false });
    await confirm();
    const first = keyOfCall(0);
    expect(first).toEqual(expect.any(String));
    expect(first).not.toBe('');

    // Closed and opened again: a new conversion, so a new key.
    await render({ blank: false }, 'INACTIVE');
    await render({ blank: false });
    await confirm();
    expect(keyOfCall(1)).toEqual(expect.any(String));
    expect(keyOfCall(1)).not.toBe(first);
  });

  it.each([
    [false, 'settings.sources.wiki.convert.intro'],
    [true, 'settings.sources.wiki.convert.introInPlace'],
  ])('shows the source name unescaped (blank: %s)', async (blank, key) => {
    // i18next escapes interpolated values, so "R&D" would read "R&amp;D".
    await render({ blank, name: 'R&D' });
    expect(t).toHaveBeenCalledWith(key, {
      name: 'R&D',
      interpolation: { escapeValue: false },
    });
  });
});
