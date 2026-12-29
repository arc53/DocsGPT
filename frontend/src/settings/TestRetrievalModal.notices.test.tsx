import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('../hooks', () => ({
  useMediaQuery: () => ({ isMobile: false, isDesktop: true }),
}));

vi.mock('react-redux', () => ({
  useSelector: () => 'token',
}));

const { t } = vi.hoisted(() => ({
  t: vi.fn((...args: [string, Record<string, unknown>?]) => args[0]),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t }),
}));

const testSourceRetrieval = vi.fn();
const updateSourceConfig = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    testSourceRetrieval: (...args: unknown[]) => testSourceRetrieval(...args),
    updateSourceConfig: (...args: unknown[]) => updateSourceConfig(...args),
  },
}));

import type { Doc } from '../models/misc';
import TestRetrievalModal from './TestRetrievalModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const doc = (config: Doc['config'], fields: Partial<Doc> = {}): Doc =>
  ({ id: 'src-1', name: 'Handbook', config, ...fields }) as Doc;

const alerts = () =>
  Array.from(document.body.querySelectorAll<HTMLElement>('[role="alert"]'));

describe('TestRetrievalModal notices', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    t.mockClear();
    testSourceRetrieval.mockReset();
    updateSourceConfig.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = (document: Doc) =>
    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          document={document}
        />,
      );
    });

  it('sizes the Run button to the query field row', () => {
    render(doc(undefined));
    const run = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('[data-slot="button"]'),
    ).find((b) => b.textContent === 'settings.sources.testRetrieval.run');
    expect(run?.getAttribute('data-size')).toBe('field');
    expect(run?.getAttribute('data-shape')).toBe('default');
    // 38px, the height of the Input beside it.
    expect(run?.className).toContain('h-9.5');
  });

  it('shows an invalid prescreen config as a warning Alert with an icon', () => {
    render(
      doc({
        retrieval: { chunks: 10, prescreen: { candidate_k: 5, max_keep: 3 } },
      } as Doc['config']),
    );

    const warning = alerts().find((el) =>
      el.textContent?.includes(
        'settings.sources.configModal.prescreenInvalidHint',
      ),
    );
    expect(warning).toBeDefined();
    expect(warning?.className).toContain('text-warning');
    expect(warning?.querySelector('svg')).not.toBeNull();
  });

  it.each(['failed', 'modelUnavailable'])(
    'explains a %s run in a destructive alert',
    async (kind) => {
      if (kind === 'modelUnavailable') {
        testSourceRetrieval.mockResolvedValue({
          ok: false,
          json: async () => ({
            success: false,
            code: 'model_unavailable',
            message: 'English only',
          }),
        });
      } else {
        testSourceRetrieval.mockRejectedValue(new Error('network'));
      }
      render(doc(undefined));

      const input =
        document.body.querySelector<HTMLInputElement>('input[type="text"]');
      expect(input).not.toBeNull();
      const setValue = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )?.set;
      act(() => {
        setValue?.call(input, 'fuel surcharge');
        input?.dispatchEvent(new Event('input', { bubbles: true }));
      });
      await act(async () => {
        input?.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
        );
      });

      const error = alerts().find((el) =>
        el.textContent?.includes(
          'settings.sources.testRetrieval.errors.' + kind,
        ),
      );
      expect(error).toBeDefined();
      expect(error?.className).toContain('text-destructive');
      expect(error?.querySelector('svg')).not.toBeNull();
    },
  );

  it('says no chunks in a small text-only EmptyState, not a dashed box', async () => {
    testSourceRetrieval.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        chunks: [],
        total: 0,
        retriever: 'classic',
        latency_ms: 84,
      }),
    });
    render(doc(undefined));
    const input =
      document.body.querySelector<HTMLInputElement>('input[type="text"]');
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(input, 'fuel surcharge');
      input?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      input?.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const empty = document.body.querySelector<HTMLElement>(
      '[data-slot="empty-state"]',
    );
    expect(empty?.dataset.size).toBe('sm');
    expect(empty?.querySelector('svg')).toBeNull();
    expect(document.body.querySelector('.border-dashed')).toBeNull();
  });

  // O5: a result is a place on the modal's card surface (outline Card), and
  // its rank a neutral Badge rather than a fill on a fill.
  it('draws each result as an outline Card with a neutral rank Badge', async () => {
    testSourceRetrieval.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        chunks: [
          {
            rank: 1,
            text: '7.2 Insurance.',
            title: 'Nordhaven',
            filename: 'nordhaven.pdf',
            source: 'nordhaven.pdf',
            tokens: 412,
            score: 0.84,
            score_kind: 'cosine_similarity',
          },
        ],
        total: 1,
        retriever: 'classic',
        latency_ms: 84,
      }),
    });
    render(doc(undefined));
    const input =
      document.body.querySelector<HTMLInputElement>('input[type="text"]');
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(input, 'insurance');
      input?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      input?.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const rank = Array.from(
      document.body.querySelectorAll<HTMLElement>('[data-slot="badge"]'),
    ).find((el) => el.textContent === '#1')!;
    expect(rank).toBeDefined();
    expect(rank.dataset.variant).toBe('neutral');
    expect(rank.className).toContain('font-mono');
    const card = rank.closest<HTMLElement>('[data-slot="card"]')!;
    expect(card).not.toBeNull();
    expect(card.dataset.variant).toBe('outline');
    expect(card.className).not.toContain('bg-muted');
  });

  it('offers the comparison only where the operator turned the model on, and sends it', async () => {
    render(doc(undefined));
    expect(document.body.querySelector('#test-retrieval-compare')).toBeNull();

    testSourceRetrieval.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        chunks: [
          {
            rank: 1,
            text: 'Insurance terms.',
            title: 'Nordhaven',
            filename: 'nordhaven.pdf',
            source: 'nordhaven.pdf',
            tokens: 12,
            score: 0.71,
            score_kind: 'cosine_similarity',
            relevance: 0.88,
          },
        ],
        candidates: [
          {
            rank: null,
            rank_before: 1,
            text: 'Fleet list.',
            title: 'Nordhaven',
            filename: 'nordhaven.pdf',
            source: 'nordhaven.pdf',
            tokens: 9,
            score: 0.84,
            score_kind: 'cosine_similarity',
            relevance: 0.03,
            kept: false,
            baseline: true,
          },
        ],
        relevance: { applied: true, fallback: null, latency_ms: 240 },
        total: 1,
        retriever: 'classic',
        latency_ms: 300,
      }),
    });
    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          document={doc(undefined)}
          decision={{ relevance: true }}
        />,
      );
    });
    const toggle = document.body.querySelector<HTMLButtonElement>(
      '#test-retrieval-compare',
    );
    expect(toggle).not.toBeNull();
    act(() => toggle!.click());

    const input =
      document.body.querySelector<HTMLInputElement>('input[type="text"]');
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(input, 'insurance');
      input?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      input?.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    expect(testSourceRetrieval.mock.calls[0][1].compare).toBe(true);
    const text = document.body.textContent ?? '';
    expect(text).toContain(
      'settings.sources.testRetrieval.relevanceRun.applied',
    );
    expect(text).toContain('settings.sources.testRetrieval.compareTitle');
    expect(text).toContain(
      'settings.sources.testRetrieval.compareStatus.dropped',
    );
    expect(text).toContain('88%');
  });

  const okRun = () =>
    testSourceRetrieval.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        chunks: [],
        total: 0,
        retriever: 'classic',
        latency_ms: 50,
      }),
    });

  const renderWith = (document: Doc, onSaved = vi.fn()) => {
    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          document={document}
          decision={{ relevance: true }}
          onSaved={onSaved}
        />,
      );
    });
    return onSaved;
  };

  const typeQuery = (value: string) => {
    const input =
      document.body.querySelector<HTMLInputElement>('input[type="text"]')!;
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    return input;
  };

  const pick = (label: string) =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        '[data-slot="toggle-group-item"]',
      ),
    ).find(
      (b) =>
        b.textContent ===
        `settings.sources.retrievalOptions.relevance.${label}`,
    )!;

  const saveButton = () =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('button'),
    ).find((b) => b.textContent === 'actions.save');

  it('re-runs the test with the strictness picked in the settings', async () => {
    okRun();
    renderWith(doc(undefined));
    typeQuery('insurance');
    expect(pick('modes.off').getAttribute('data-state')).toBe('on');
    // A SettingRow inside Advanced settings, not a loose row by the query.
    const advanced = pick('modes.off').closest<HTMLElement>(
      '[data-slot="collapsible"]',
    )!;
    expect(advanced).not.toBeNull();
    // Closed, the disclosure is inert (which jsdom ignores): open it first,
    // as a person would, before picking in it.
    const trigger = document.body.querySelector<HTMLButtonElement>(
      `[aria-controls="${advanced.id}"]`,
    )!;
    await act(async () => trigger.click());
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(advanced.hasAttribute('inert')).toBe(false);
    await act(async () => pick('presets.strict').click());
    expect(testSourceRetrieval).toHaveBeenCalledTimes(1);
    expect(testSourceRetrieval.mock.calls[0][1].retrieval.reranker).toEqual({
      type: 'decision',
      min_relevance: 0.5,
      candidate_k: null,
    });
    await act(async () => pick('modes.reorder').click());
    expect(testSourceRetrieval.mock.calls[1][1].retrieval.reranker).toEqual({
      type: 'decision',
      min_relevance: null,
      candidate_k: null,
    });
  });

  // The tester's picker stands in for the Relevance group's mode select and
  // strictness row, so the relevance pick shows once, in either reranker mode.
  it('shows one relevance strictness control, whatever the saved mode', () => {
    const strictnessGroups = () =>
      document.body.querySelectorAll('[data-slot="toggle-group"]');
    for (const config of [
      undefined,
      {
        retrieval: { reranker: { type: 'decision', min_relevance: 0.3 } },
      } as Doc['config'],
    ]) {
      renderWith(doc(config));
      expect(strictnessGroups()).toHaveLength(1);
      expect(
        document.body.querySelector('#test-retrieval-strictness'),
      ).not.toBeNull();
      expect(
        document.body.querySelector('#retrieval-relevance-strictness'),
      ).toBeNull();
      expect(
        document.body.querySelector('#retrieval-relevance-mode'),
      ).toBeNull();
    }
  });

  it('offers no strictness picker while the model is off', () => {
    render(
      doc({
        retrieval: { reranker: { type: 'decision', min_relevance: 0.3 } },
      } as Doc['config']),
    );
    expect(
      document.body.querySelector('[data-slot="toggle-group-item"]'),
    ).toBeNull();
    expect(document.body.querySelector('#retrieval-relevance-mode')).toBeNull();
  });

  const footer = () =>
    document.body.querySelector<HTMLElement>('[data-slot="modal-footer"]');

  const setChunks = (value: string) => {
    const input =
      document.body.querySelector<HTMLInputElement>('#retrieval-chunks')!;
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };

  const run = async () => {
    const input =
      document.body.querySelector<HTMLInputElement>('input[type="text"]')!;
    await act(async () => {
      input.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
  };

  it('offers no Save after a run with the settings as saved', async () => {
    okRun();
    renderWith(doc({ retrieval: { chunks: 4 } }));
    expect(footer()).toBeNull();
    typeQuery('insurance');
    await run();
    expect(testSourceRetrieval).toHaveBeenCalledTimes(1);
    expect(footer()).toBeNull();
    expect(saveButton()).toBeUndefined();
  });

  it('keeps the status above a stacked phone footer and a single desktop action row', () => {
    renderWith(doc({ retrieval: { chunks: 4 } }));
    setChunks('8');

    const status = footer()!.querySelector('[role="status"]')!;
    const row = saveButton()!.parentElement!;
    expect(status.nextElementSibling).toBe(row);
    expect(row.classList.contains('flex-col')).toBe(true);
    expect(row.classList.contains('sm:flex-row')).toBe(true);
    expect(
      Array.from(
        row.querySelectorAll('button'),
        (button) => button.textContent,
      ),
    ).toEqual([
      'settings.sources.testRetrieval.reset',
      'actions.cancel',
      'actions.save',
    ]);
  });

  it('enables Save only once the shown result ran with the changed settings', async () => {
    okRun();
    renderWith(doc({ retrieval: { chunks: 4 } }));
    typeQuery('insurance');

    setChunks('8');
    // The footer appears with the change, but Save waits for a run.
    expect(footer()).not.toBeNull();
    expect(saveButton()?.disabled).toBe(true);
    expect(footer()!.textContent).toContain(
      'settings.sources.testRetrieval.runToSave',
    );

    await run();
    expect(saveButton()?.disabled).toBe(false);
    expect(footer()!.textContent).toContain(
      'settings.sources.testRetrieval.unsavedChanges',
    );

    // Edited since the run: the shown result no longer matches the form.
    setChunks('9');
    expect(saveButton()?.disabled).toBe(true);
    expect(footer()!.textContent).toContain(
      'settings.sources.testRetrieval.runToSave',
    );
  });

  it('puts the saved settings back with Reset', async () => {
    renderWith(doc({ retrieval: { chunks: 4 } }));
    setChunks('8');
    const reset = Array.from(
      footer()!.querySelectorAll<HTMLButtonElement>('button'),
    ).find((b) => b.textContent === 'settings.sources.testRetrieval.reset')!;
    act(() => reset.click());
    expect(
      document.body.querySelector<HTMLInputElement>('#retrieval-chunks')!.value,
    ).toBe('4');
    expect(footer()).toBeNull();
  });

  it('saves the tested retrieval block to the source for an editor', async () => {
    okRun();
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    });
    const onSaved = renderWith(
      doc({ retrieval: { chunks: 4 }, chunking: { max_tokens: 900 } }),
    );
    // Nothing changed, so nothing to save.
    expect(saveButton()).toBeUndefined();
    typeQuery('insurance');
    await act(async () => pick('presets.balanced').click());
    expect(saveButton()?.disabled).toBe(false);
    await act(async () => saveButton()!.click());

    const [id, body] = updateSourceConfig.mock.calls[0];
    expect(id).toBe('src-1');
    // The whole tested retrieval block, and only it: the PATCH keeps the rest.
    expect(Object.keys(body)).toEqual(['retrieval']);
    expect(body.retrieval).toEqual(
      testSourceRetrieval.mock.calls[0][1].retrieval,
    );
    expect(body.retrieval.chunks).toBe(4);
    expect(body.retrieval.reranker.min_relevance).toBe(0.3);
    expect(onSaved).toHaveBeenCalledWith(
      body.retrieval,
      expect.objectContaining({ id: 'src-1' }),
    );
    // The form is the source's now: the footer goes, with no "Saved" Alert.
    expect(footer()).toBeNull();
    expect(alerts()).toHaveLength(0);
  });

  // The Alert sits above the results, out of sight once a run scrolled down.
  it('brings a failed save into view', async () => {
    okRun();
    updateSourceConfig.mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => ({ success: false }),
    });
    const scrolled: Element[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this);
    };
    try {
      renderWith(doc({ retrieval: { chunks: 4 } }));
      typeQuery('insurance');
      await act(async () => pick('presets.balanced').click());
      scrolled.length = 0;
      await act(async () => saveButton()!.click());
      const error = alerts().find((el) =>
        el.textContent?.includes(
          'settings.sources.configModal.errors.saveFailed',
        ),
      );
      expect(error).toBeDefined();
      expect(scrolled).toContain(error);
    } finally {
      delete (Element.prototype as Partial<Element>).scrollIntoView;
    }
  });

  it('offers no Save to source to a viewer, and no hint line', () => {
    renderWith(
      doc(undefined, {
        access: 'viewer',
        allowed_actions: ['use', 'view_config'],
      }),
    );
    setChunks('8');
    expect(footer()).toBeNull();
    expect(saveButton()).toBeUndefined();
    expect(document.body.textContent).not.toContain('notSavedHint');
  });

  const renderStore = (storeCapabilities: string[] | null) =>
    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="ACTIVE"
          setModalState={() => undefined}
          document={doc(undefined)}
          storeCapabilities={storeCapabilities}
        />,
      );
    });

  it('says the filter runs after the search only where the store lacks filtered_search', () => {
    const line = 'settings.sources.testRetrieval.filter.afterSearch';
    renderStore(['keyed_lookup']);
    expect(document.body.textContent).toContain(line);
    renderStore(['filtered_search', 'score_threshold']);
    expect(document.body.textContent).not.toContain(line);
    renderStore(null);
    expect(document.body.textContent).not.toContain(line);
    // The filter itself is offered on every store.
    expect(document.body.textContent).toContain(
      'settings.sources.testRetrieval.filter.path',
    );
  });

  it('sends the document filter with the run, and says when it ran after the search', async () => {
    const result = (filter: Record<string, unknown> | null) => ({
      ok: true,
      json: async () => ({
        success: true,
        chunks: [],
        total: 0,
        retriever: 'classic',
        latency_ms: 50,
        filter,
      }),
    });
    testSourceRetrieval
      .mockResolvedValueOnce(result(null))
      .mockResolvedValueOnce(
        result({
          doc_ids: [],
          path_prefix: 'contracts/',
          date_from: null,
          date_to: null,
          applied: 'after_search',
        }),
      );
    render(doc(undefined));
    typeQuery('insurance');
    await run();
    // No filter set: none is sent, and no notice is shown.
    expect(testSourceRetrieval.mock.calls[0][1]).not.toHaveProperty('filter');
    expect(document.body.textContent).not.toContain(
      'settings.sources.testRetrieval.filteredAfterSearch',
    );

    const path = Array.from(
      document.body.querySelectorAll<HTMLInputElement>('input'),
    ).find(
      (el) =>
        el.labels?.[0]?.textContent ===
        'settings.sources.testRetrieval.filter.path',
    )!;
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(path, ' contracts/ ');
      path.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await run();
    expect(testSourceRetrieval.mock.calls[1][1].filter).toEqual({
      path_prefix: 'contracts/',
    });
    expect(document.body.textContent).toContain(
      'settings.sources.testRetrieval.filteredAfterSearch',
    );
  });

  const filterInput = (label: string) =>
    Array.from(document.body.querySelectorAll<HTMLInputElement>('input')).find(
      (el) =>
        el.labels?.[0]?.textContent ===
        `settings.sources.testRetrieval.filter.${label}`,
    )!;

  const nameResult = (
    matched_documents: number | null,
    fields: Record<string, string | null> = {},
  ) => ({
    ok: true,
    json: async () => ({
      success: true,
      chunks: [],
      total: 0,
      retriever: 'classic',
      latency_ms: 50,
      filter: {
        doc_ids: [],
        name_contains: 'X1241241',
        path_prefix: null,
        date_from: null,
        date_to: null,
        matched_documents,
        applied: 'in_search',
        ...fields,
      },
    }),
  });

  const emptyState = () =>
    document.body.querySelector<HTMLElement>('[data-slot="empty-state"]');

  it('puts the name into the no-document sentence as typed, with no HTML entities', async () => {
    testSourceRetrieval.mockResolvedValue(
      nameResult(0, { name_contains: 'R&D <q> a/b' }),
    );
    render(doc(undefined));
    typeQuery('how do I set it up');
    await run();
    expect(emptyState()?.textContent).toBe(
      'settings.sources.testRetrieval.filter.noDocumentNamed',
    );
    expect(t).toHaveBeenCalledWith(
      'settings.sources.testRetrieval.filter.noDocumentNamed',
      expect.objectContaining({
        name: 'R&D <q> a/b',
        interpolation: { escapeValue: false },
      }),
    );
  });

  it.each([
    ['a name and a path', { path_prefix: 'contracts/' }],
    ['a name and a date', { date_from: '2026-01-01' }],
    ['only a path', { name_contains: null, path_prefix: 'contracts/' }],
    ['only a date', { name_contains: null, date_to: '2026-01-01' }],
  ])(
    'says no document matches the filter when %s matched none',
    async (_label, fields) => {
      testSourceRetrieval.mockResolvedValue(nameResult(0, fields));
      render(doc(undefined));
      typeQuery('how do I set it up');
      await run();
      expect(emptyState()?.textContent).toBe(
        'settings.sources.testRetrieval.filter.noDocumentMatches',
      );
    },
  );

  it('sends the name filter, and says no document has that name when none matched', async () => {
    testSourceRetrieval.mockResolvedValue(nameResult(0));
    render(doc(undefined));
    typeQuery('how do I set it up');
    const name = filterInput('name');
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(name, ' X1241241 ');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await run();
    expect(testSourceRetrieval.mock.calls[0][1].filter).toEqual({
      name_contains: 'X1241241',
    });
    const empty = document.body.querySelector<HTMLElement>(
      '[data-slot="empty-state"]',
    );
    expect(empty?.textContent).toContain(
      'settings.sources.testRetrieval.filter.noDocumentNamed',
    );
    expect(empty?.textContent).not.toContain(
      'settings.sources.testRetrieval.empty',
    );
  });

  it.each([3, null])(
    'keeps the plain empty state when the name matched %s documents',
    async (matched) => {
      testSourceRetrieval.mockResolvedValue(nameResult(matched));
      render(doc(undefined));
      typeQuery('how do I set it up');
      await run();
      const empty = document.body.querySelector<HTMLElement>(
        '[data-slot="empty-state"]',
      );
      expect(empty?.textContent).toBe('settings.sources.testRetrieval.empty');
    },
  );

  it('shows a name that matches too many documents as the run error', async () => {
    const message =
      "More than 200 documents have 'manual' in their title, file name or path. Give more of the name.";
    testSourceRetrieval.mockResolvedValue({
      ok: false,
      status: 400,
      json: async () => ({ success: false, message }),
    });
    render(doc(undefined));
    typeQuery('how do I set it up');
    await run();
    const error = alerts().find((el) => el.textContent?.includes(message));
    expect(error?.className).toContain('text-destructive');
  });

  it("shows each chunk's document title and location, and the retriever's label", async () => {
    testSourceRetrieval.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        chunks: [
          {
            rank: 1,
            text: '4.2 Demurrage.',
            title: 'cma-2026.pdf',
            filename: 'cma-2026.pdf',
            source: 'cma-2026.pdf',
            tokens: 193,
            score: 0.84,
            score_kind: 'cosine_similarity',
            metadata: {
              title: 'Carrier Master Agreement 2026',
              location: 'p. 14, § 4 Charges › 4.2 Demurrage',
            },
          },
          {
            rank: 2,
            text: 'Reefer surcharge 2025.',
            title: null,
            filename: 'reefer-surcharges-2025.txt',
            source: 'reefer-surcharges-2025.txt',
            tokens: 61,
            score: 0.73,
            score_kind: 'cosine_similarity',
            metadata: {},
          },
        ],
        total: 2,
        retriever: 'classic',
        latency_ms: 412,
      }),
    });
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled;
    render(doc(undefined));
    typeQuery('demurrage');
    await run();

    const text = document.body.textContent ?? '';
    expect(text).toContain('Carrier Master Agreement 2026');
    expect(text).toContain('p. 14, § 4 Charges › 4.2 Demurrage');
    // A chunk with no title or location: its file name, and no location item.
    expect(text).toContain('reefer-surcharges-2025.txt');
    const cards = document.body.querySelectorAll('[data-slot="card"]');
    expect(cards[1].querySelectorAll('[data-slot="meta-item"]')).toHaveLength(
      1,
    );
    expect(text).toContain(
      'settings.sources.retrievalOptions.retrieval.retrievers.classic',
    );
    // Nothing is cut in jsdom (no layout), so no "Show full chunk".
    expect(text).not.toContain('settings.sources.testRetrieval.showMore');
    // The run brings its summary into view.
    expect(scrolled).toHaveBeenCalled();
    delete (Element.prototype as Partial<Element>).scrollIntoView;
  });

  // React reuses rank 1's card for the next run's rank 1, so an open
  // preview must not carry over to a different chunk.
  it('closes an open chunk preview when the next run puts another chunk in its place', async () => {
    const chunkRun = (text: string) =>
      testSourceRetrieval.mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          success: true,
          chunks: [
            {
              rank: 1,
              text,
              title: null,
              filename: 'a.txt',
              source: 'a.txt',
              tokens: 10,
              score: 0.8,
              score_kind: 'cosine_similarity',
            },
          ],
          total: 1,
          retriever: 'classic',
          latency_ms: 10,
        }),
      });
    // jsdom has no layout: a long chunk overflows its clamp, a short one fits.
    const height = Object.getOwnPropertyDescriptor(
      HTMLElement.prototype,
      'scrollHeight',
    );
    Object.defineProperty(HTMLElement.prototype, 'scrollHeight', {
      configurable: true,
      get(this: HTMLElement) {
        return (this.textContent ?? '').startsWith('Long') ? 200 : 0;
      },
    });
    Element.prototype.scrollIntoView = vi.fn();
    try {
      render(doc(undefined));
      typeQuery('demurrage');
      chunkRun('Long chunk that the clamp cuts off.');
      await run();
      const toggle = () =>
        Array.from(document.body.querySelectorAll('button')).find((b) =>
          b.textContent?.startsWith('settings.sources.testRetrieval.show'),
        );
      expect(toggle()?.textContent).toBe(
        'settings.sources.testRetrieval.showMore',
      );
      act(() => toggle()!.click());
      expect(toggle()?.textContent).toBe(
        'settings.sources.testRetrieval.showLess',
      );

      chunkRun('Short chunk.');
      await run();
      expect(document.body.textContent).toContain('Short chunk.');
      expect(toggle()).toBeUndefined();
    } finally {
      if (height)
        Object.defineProperty(HTMLElement.prototype, 'scrollHeight', height);
      else Reflect.deleteProperty(HTMLElement.prototype, 'scrollHeight');
      delete (Element.prototype as Partial<Element>).scrollIntoView;
    }
  });

  // The modal stays mounted across sources, so a save that lands after
  // another source opened is that first source's, not the open one's.
  it("keeps the open source's baseline when an earlier source's save lands", async () => {
    okRun();
    let finish: (value: unknown) => void = () => undefined;
    updateSourceConfig.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const sourceA = doc({ retrieval: { chunks: 4 } });
    const onSaved = renderWith(sourceA);
    typeQuery('insurance');
    setChunks('8');
    await run();
    await act(async () => saveButton()!.click());
    expect(updateSourceConfig).toHaveBeenCalledTimes(1);

    // Source B opens in the same modal while A's save is in flight.
    const sourceB = doc({ retrieval: { chunks: 6 } }, { id: 'src-2' });
    renderWith(sourceB, onSaved);
    await act(async () => {
      finish({ ok: true, json: async () => ({ success: true }) });
    });

    // B's form and baseline stay B's: nothing to save or reset.
    expect(
      document.body.querySelector<HTMLInputElement>('#retrieval-chunks')!.value,
    ).toBe('6');
    expect(footer()).toBeNull();
    // The list entry that updates is A's, with A's tested block.
    expect(onSaved).toHaveBeenCalledTimes(1);
    const [retrieval, saved] = onSaved.mock.calls[0];
    expect(retrieval.chunks).toBe(8);
    expect(saved.id).toBe('src-1');
  });

  // Reopening the same source while its save is in flight shows the list's
  // copy, from before the save; the save that lands is that source's.
  it('moves the baseline when the same source reopened during its save', async () => {
    okRun();
    let finish: (value: unknown) => void = () => undefined;
    updateSourceConfig.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const onSaved = renderWith(doc({ retrieval: { chunks: 4 } }));
    typeQuery('insurance');
    setChunks('8');
    await run();
    await act(async () => saveButton()!.click());

    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="INACTIVE"
          setModalState={() => undefined}
          document={null}
        />,
      );
    });
    renderWith(doc({ retrieval: { chunks: 4 } }), onSaved);
    await act(async () => {
      finish({ ok: true, json: async () => ({ success: true }) });
    });

    // The form keeps what the reopened modal shows; the source holds 8 now,
    // so 4 is a change to test and save.
    expect(
      document.body.querySelector<HTMLInputElement>('#retrieval-chunks')!.value,
    ).toBe('4');
    expect(footer()).not.toBeNull();
    typeQuery('insurance');
    await run();
    expect(saveButton()?.disabled).toBe(false);
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  // Two saves of one source, the second from a reopening: the user's last
  // save is the one the baseline and the list keep, whichever lands last.
  it("keeps the later save's baseline when an earlier save of the source lands after it", async () => {
    okRun();
    const finishes: ((value: unknown) => void)[] = [];
    updateSourceConfig.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishes.push(resolve);
        }),
    );
    const onSaved = renderWith(doc({ retrieval: { chunks: 4 } }));
    typeQuery('insurance');
    setChunks('8');
    await run();
    await act(async () => saveButton()!.click());

    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="INACTIVE"
          setModalState={() => undefined}
          document={null}
        />,
      );
    });
    renderWith(doc({ retrieval: { chunks: 4 } }), onSaved);
    typeQuery('insurance');
    setChunks('6');
    await run();
    await act(async () => saveButton()!.click());
    expect(finishes).toHaveLength(2);

    const ok = { ok: true, json: async () => ({ success: true }) };
    await act(async () => finishes[1](ok));
    await act(async () => finishes[0](ok));

    expect(
      document.body.querySelector<HTMLInputElement>('#retrieval-chunks')!.value,
    ).toBe('6');
    expect(footer()).toBeNull();
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onSaved.mock.calls[0][0].chunks).toBe(6);
  });

  // The later save failed, so the earlier one is what the server holds.
  it('keeps an earlier save of the source when the later one fails', async () => {
    okRun();
    const finishes: ((value: unknown) => void)[] = [];
    updateSourceConfig.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishes.push(resolve);
        }),
    );
    const onSaved = renderWith(doc({ retrieval: { chunks: 4 } }));
    typeQuery('insurance');
    setChunks('8');
    await run();
    await act(async () => saveButton()!.click());

    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="INACTIVE"
          setModalState={() => undefined}
          document={null}
        />,
      );
    });
    renderWith(doc({ retrieval: { chunks: 4 } }), onSaved);
    typeQuery('insurance');
    setChunks('6');
    await run();
    await act(async () => saveButton()!.click());
    expect(finishes).toHaveLength(2);

    await act(async () =>
      finishes[1]({ ok: false, status: 500, json: async () => ({}) }),
    );
    await act(async () =>
      finishes[0]({ ok: true, json: async () => ({ success: true }) }),
    );

    // The form keeps 6; the source holds 8, so 6 is still a change.
    expect(
      document.body.querySelector<HTMLInputElement>('#retrieval-chunks')!.value,
    ).toBe('6');
    expect(footer()).not.toBeNull();
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onSaved.mock.calls[0][0].chunks).toBe(8);
    // Reset puts back what the source holds.
    const reset = Array.from(
      footer()!.querySelectorAll<HTMLButtonElement>('button'),
    ).find((b) => b.textContent === 'settings.sources.testRetrieval.reset')!;
    act(() => reset.click());
    expect(
      document.body.querySelector<HTMLInputElement>('#retrieval-chunks')!.value,
    ).toBe('8');
  });

  // The modal stays mounted across openings, so a run that lands after the
  // next opening belongs to the source it was started on.
  const pendingRun = () => {
    let finish: (value: unknown) => void = () => undefined;
    testSourceRetrieval.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    return (text: string) =>
      finish({
        ok: true,
        json: async () => ({
          success: true,
          chunks: [
            {
              rank: 1,
              text,
              title: 'a.pdf',
              filename: 'a.pdf',
              source: 'a.pdf',
              tokens: 3,
              score: 0.9,
              score_kind: 'cosine_similarity',
            },
          ],
          total: 1,
          retriever: 'classic',
          latency_ms: 5,
        }),
      });
  };
  const runButton = () =>
    Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('[data-slot="button"]'),
    ).find((b) => b.textContent === 'settings.sources.testRetrieval.run')!;
  const closeModal = () =>
    act(() => {
      root.render(
        <TestRetrievalModal
          modalState="INACTIVE"
          setModalState={() => undefined}
          document={null}
        />,
      );
    });

  it("keeps an earlier opening's run out of the next source's modal", async () => {
    const finishA = pendingRun();
    renderWith(doc({ retrieval: { chunks: 4 } }));
    typeQuery('insurance');
    setChunks('8');
    await run();
    expect(testSourceRetrieval).toHaveBeenCalledTimes(1);

    closeModal();
    renderWith(doc({ retrieval: { chunks: 4 } }, { id: 'src-2' }));
    setChunks('8');
    await act(async () => finishA('A-only passage'));

    // B shows no result, and Save waits for a run on B with this form.
    expect(document.body.textContent).not.toContain('A-only passage');
    expect(saveButton()?.disabled).toBe(true);
    expect(footer()!.textContent).toContain(
      'settings.sources.testRetrieval.runToSave',
    );
  });

  it("keeps the next opening's own run going when an earlier run lands", async () => {
    const finishA = pendingRun();
    renderWith(doc({ retrieval: { chunks: 4 } }));
    typeQuery('insurance');
    await run();

    closeModal();
    renderWith(doc({ retrieval: { chunks: 4 } }, { id: 'src-2' }));
    const finishB = pendingRun();
    typeQuery('fuel');
    setChunks('8');
    await run();
    expect(testSourceRetrieval).toHaveBeenCalledTimes(2);
    expect(testSourceRetrieval.mock.calls[1][0]).toBe('src-2');

    await act(async () => finishA('A-only passage'));
    // B's run is still in flight: the Run button keeps loading.
    expect(runButton().disabled).toBe(true);
    expect(document.body.textContent).not.toContain('A-only passage');

    await act(async () => finishB('B passage'));
    expect(runButton().disabled).toBe(false);
    expect(document.body.textContent).toContain('B passage');
    expect(saveButton()?.disabled).toBe(false);
  });
});
