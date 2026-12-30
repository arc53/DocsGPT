import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    // A row's address is part of its buttons' names.
    t: (key: string, opts?: { address?: string; count?: number }) =>
      opts?.address
        ? `${key} ${opts.address}`
        : opts?.count !== undefined
          ? `${key}(${opts.count})`
          : key,
  }),
}));

// No store by default (every selector reads null); a team test sets one.
const redux = vi.hoisted(() => ({
  state: null as null | Record<string, unknown>,
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => {
    if (!redux.state) return null;
    try {
      return selector(redux.state) ?? null;
    } catch {
      return null;
    }
  },
  useDispatch: () => vi.fn(),
}));

const { updateSourceConfig, updateSource, service } = vi.hoisted(() => {
  const updateSourceConfig = vi.fn();
  const updateSource = vi.fn();
  return {
    updateSourceConfig,
    updateSource,
    service: {
      updateSourceConfig,
      updateSource,
      manageSync: vi.fn(),
      getWebsite: vi.fn(),
      saveWebsite: vi.fn(),
    },
  };
});
vi.mock('../api/services/userService', () => ({ default: service }));

import type { Doc } from '../models/misc';
import type { DecisionFeatures } from './components/RetrievalOptions';
import SourceConfigModal from './SourceConfigModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const doc = (fields: Partial<Doc>): Doc => ({
  id: 'src-1',
  name: 'Contracts',
  date: '',
  model: '',
  ...fields,
});

describe('SourceConfigModal access', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = async (document: Doc, decision?: DecisionFeatures) => {
    await act(async () => {
      root.render(
        <SourceConfigModal
          modalState="ACTIVE"
          setModalState={vi.fn()}
          document={document}
          onReingest={vi.fn()}
          onEnableGraphRAG={vi.fn()}
          decision={decision}
        />,
      );
    });
  };

  const readOnlyNotice = () =>
    document.body.textContent?.includes('common.viewOnlyNotice');

  const buttonLabels = () =>
    Array.from(document.body.querySelectorAll('button')).map(
      (b) => b.textContent,
    );

  it('a viewer with view_config only sees the read-only notice', async () => {
    await render(
      doc({
        access: 'viewer',
        ownership: 'team',
        team_access: 'viewer',
        allowed_actions: ['use', 'view_config'],
      }),
    );
    expect(readOnlyNotice()).toBe(true);
    const note = document.body.querySelector('[data-slot="alert"]');
    expect(note?.getAttribute('role')).toBe('note');
    // View-only: no Save, and Cancel becomes a lone Close.
    expect(buttonLabels()).not.toContain('settings.sources.configModal.save');
    expect(buttonLabels()).not.toContain('cancel');
    expect(buttonLabels()).toContain('common.close');
  });

  it('an editor can edit (no read-only notice)', async () => {
    await render(
      doc({
        access: 'editor',
        ownership: 'team',
        team_access: 'editor',
        allowed_actions: ['edit', 'use', 'view_config'],
      }),
    );
    expect(readOnlyNotice()).toBe(false);
    expect(buttonLabels()).toContain('settings.sources.configModal.save');
    expect(buttonLabels()).toContain('cancel');
  });

  it('follows allowed_actions over the legacy team_access', async () => {
    await render(
      doc({
        access: 'viewer',
        ownership: 'team',
        team_access: 'editor',
        allowed_actions: ['use', 'view_config'],
      }),
    );
    expect(readOnlyNotice()).toBe(true);
  });

  it('an owned source without access fields is editable', async () => {
    await render(doc({}));
    expect(readOnlyNotice()).toBe(false);
  });

  it('saves a strictness picked in the Relevance section', async () => {
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, requires_reingest: false }),
    });
    await render(
      doc({
        config: {
          retrieval: {
            reranker: { type: 'decision', min_relevance: 0.3 },
          },
        },
      }),
      { relevance: true },
    );
    const strict = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>(
        '#retrieval-relevance-strictness [data-slot="toggle-group-item"]',
      ),
    ).find(
      (b) =>
        b.textContent ===
        'settings.sources.retrievalOptions.relevance.presets.strict',
    )!;
    await act(async () => strict.click());
    const save = Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.sources.configModal.save',
    )!;
    await act(async () => save.click());
    const config = updateSourceConfig.mock.calls[0][1];
    expect(config.retrieval.reranker).toEqual({
      type: 'decision',
      min_relevance: 0.5,
      candidate_k: null,
    });
    expect(config.retrieval.prescreen).toBe(null);
  });
});

describe('SourceConfigModal: read scanned pages and images', () => {
  let container: HTMLDivElement;
  let root: Root;
  const onReingest = vi.fn();
  const setModalState = vi.fn();

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    vi.clearAllMocks();
  });

  const render = async (document: Doc, sourceOcr?: 'paid' | 'free' | 'off') => {
    await act(async () => {
      root.render(
        <SourceConfigModal
          modalState="ACTIVE"
          setModalState={setModalState}
          document={document}
          onReingest={onReingest}
          onEnableGraphRAG={vi.fn()}
          sourceOcr={sourceOcr}
        />,
      );
    });
  };

  const ocrSwitch = () =>
    document.body.querySelector<HTMLButtonElement>('#parsing-ocr');
  const button = (label: string) =>
    Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent === label,
    );

  it.each<[string, Partial<Doc>, 'paid' | 'free' | 'off' | undefined, boolean]>(
    [
      ['an upload where OCR is billed', { type: 'local' }, 'paid', true],
      ['an upload where OCR is free', { type: 'local' }, 'free', true],
      ['a drive', { type: 'connector:file' }, 'paid', true],
      ['an upload where OCR is off', { type: 'local' }, 'off', false],
      [
        'an upload before /api/config loads',
        { type: 'local' },
        undefined,
        false,
      ],
      ['a Website source', { type: 'website' }, 'paid', false],
      ['an older website', { type: 'crawler' }, 'paid', false],
      ['a repository', { type: 'github' }, 'paid', false],
    ],
  )('%s: the switch is offered, or not', async (_, fields, mode, offered) => {
    await render(doc(fields), mode);
    expect(ocrSwitch() !== null).toBe(offered);
  });

  // A source that never set it shows links (the server's default), so the
  // switch reads on for a type newly offered it.
  it.each<[string, Partial<Doc>, boolean]>([
    ['a Website source', { type: 'website' }, true],
    ['an older website', { type: 'crawler' }, true],
    ['a repository', { type: 'github' }, true],
    ['Reddit posts', { type: 'reddit' }, true],
    ['Linear issues', { type: 'linear' }, true],
    ['a drive', { type: 'connector:file', provider: 'google_drive' }, true],
    ['a bucket', { type: 's3' }, false],
    ['an upload', { type: 'local' }, false],
  ])(
    '%s: the file-link switch is offered, or not',
    async (_, fields, offered) => {
      await render(doc(fields));
      const links = document.body.querySelector('#retrieval-show-links');
      expect(links !== null).toBe(offered);
      if (links) expect(links.getAttribute('aria-checked')).toBe('true');
    },
  );

  it('turns it off for the source, with no re-ingest asked for', async () => {
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        requires_reingest: false,
        reingest_for_ocr: false,
      }),
    });
    await render(doc({ type: 'local' }), 'paid');
    expect(ocrSwitch()!.getAttribute('aria-checked')).toBe('true');
    await act(async () => ocrSwitch()!.click());
    // Not a chunking change: no warning that saving needs a re-ingest.
    expect(document.body.textContent).not.toContain(
      'settings.sources.configModal.chunkingChangeHint',
    );
    await act(async () => button('settings.sources.configModal.save')!.click());
    expect(updateSourceConfig.mock.calls[0][1].parsing).toEqual({
      ocr: 'off',
    });
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
    expect(onReingest).not.toHaveBeenCalled();
  });

  it('turned back on for an upload with scans left out, offers the re-ingest that reads them', async () => {
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        requires_reingest: false,
        reingest_for_ocr: true,
      }),
    });
    const upload = doc({
      type: 'local',
      config: { parsing: { ocr: 'off' } },
    });
    await render(upload, 'paid');
    expect(ocrSwitch()!.getAttribute('aria-checked')).toBe('false');
    await act(async () => ocrSwitch()!.click());
    await act(async () => button('settings.sources.configModal.save')!.click());
    expect(updateSourceConfig.mock.calls[0][1].parsing).toEqual({
      ocr: 'auto',
    });
    // The prompt says what the re-ingest is for: not the chunking one.
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.reingestForOcr',
    );
    expect(document.body.textContent).not.toContain(
      'settings.sources.configModal.reingestRequired',
    );
    await act(async () => button('settings.sources.reingest')!.click());
    // Chunks added by hand are kept unless asked otherwise (D23).
    expect(onReingest).toHaveBeenCalledWith(upload, { removeManual: false });
  });

  it('offers no rebuild while the store could not be checked, and words the refused save', async () => {
    const change = { indexed: 'unknown', configured: 'faiss' };
    updateSourceConfig.mockResolvedValue({
      ok: false,
      status: 409,
      json: async () => ({
        success: false,
        code: 'vector_store_unchecked',
        message: 'English',
        vector_store_mismatch: change,
      }),
    });
    await render(doc({ type: 'local', vector_store_mismatch: change }));
    expect(document.body.textContent).toContain(
      'settings.sources.storeChange.uncheckedHelp',
    );
    expect(document.body.textContent).not.toContain(
      'settings.sources.storeChange.instructions',
    );
    await act(async () =>
      document.body
        .querySelector<HTMLButtonElement>('#chunking-dup-headers')!
        .click(),
    );
    await act(async () => button('settings.sources.configModal.save')!.click());
    expect(document.body.textContent).toContain(
      'settings.connectors.detail.syncRefusedVectorStoreUnchecked',
    );
    expect(document.body.textContent).not.toContain('English');
    expect(button('settings.sources.reingest')).toBeFalsy();
    expect(onReingest).not.toHaveBeenCalled();
  });

  it.each([
    { hasManual: true, later: false },
    { hasManual: false, later: false },
    { hasManual: false, later: true },
  ])(
    'a change of vector store waits for confirmation (manual chunks $hasManual, Later $later)',
    async ({ hasManual, later }) => {
      const change = { indexed: 'qdrant', configured: 'faiss' };
      const source = doc({ type: 'local', vector_store_mismatch: change });
      updateSourceConfig.mockResolvedValue({
        ok: true,
        json: async () => ({
          success: true,
          requires_reingest: true,
          vector_store_mismatch: change,
          store_rebuild: 'from-this-save',
          has_manual_chunks: hasManual,
          manual_chunks: hasManual ? undefined : { total: 0, unattached: 0 },
        }),
      });
      await render(source);
      expect(document.body.textContent).toContain(
        'settings.sources.storeChange.instructions',
      );
      const guide = () =>
        document.body.querySelector<HTMLAnchorElement>(
          'a[href="https://docs.docsgpt.cloud/Deploying/Vector-Stores#rebuild-a-source-after-changing-stores"]',
        );
      expect(guide()?.textContent).toBe('settings.sources.storeChange.guide');
      await act(async () =>
        document.body
          .querySelector<HTMLButtonElement>('#chunking-dup-headers')!
          .click(),
      );
      await act(async () =>
        button('settings.sources.configModal.save')!.click(),
      );
      expect(onReingest).not.toHaveBeenCalled();
      expect(guide()).not.toBeNull();
      expect(document.body.textContent).toContain(
        'settings.sources.storeChange.risks',
      );
      expect(document.body.textContent).toContain(
        'settings.sources.storeChange.confirm',
      );
      if (later) {
        await act(async () =>
          button('settings.sources.configModal.reingestLater')!.click(),
        );
        expect(setModalState).toHaveBeenCalledWith('INACTIVE');
        expect(onReingest).not.toHaveBeenCalled();
        return;
      }
      const submit = button('settings.sources.reingest')!;
      expect(submit.disabled).toBe(hasManual);
      if (hasManual) {
        expect(document.body.textContent).toContain(
          'settings.sources.storeChange.omitManual',
        );
        await act(async () =>
          document.body
            .querySelector<HTMLButtonElement>('#reingest-remove-manual')!
            .click(),
        );
      }
      expect(submit.disabled).toBe(false);
      await act(async () => submit.click());
      expect(onReingest).toHaveBeenCalledWith(source, {
        removeManual: hasManual,
        storeRebuild: 'from-this-save',
      });
    },
  );

  it('the re-ingest can also remove the chunks added by hand', async () => {
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, requires_reingest: true }),
    });
    const upload = doc({ type: 'local', config: { parsing: { ocr: 'off' } } });
    await render(upload, 'paid');
    await act(async () => ocrSwitch()!.click());
    await act(async () => button('settings.sources.configModal.save')!.click());

    const option = document.body.querySelector<HTMLButtonElement>(
      '#reingest-remove-manual',
    )!;
    expect(option.getAttribute('aria-checked')).toBe('false');
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.removeManualChunks',
    );
    await act(async () => option.click());
    await act(async () => button('settings.sources.reingest')!.click());
    expect(onReingest).toHaveBeenCalledWith(upload, { removeManual: true });
  });

  it('offers to remove the chunks added by hand only when the source holds some, with how many', async () => {
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        requires_reingest: true,
        manual_chunks: { total: 0, unattached: 0 },
      }),
    });
    const upload = doc({ type: 'local', config: { parsing: { ocr: 'off' } } });
    await render(upload, 'paid');
    await act(async () => ocrSwitch()!.click());
    await act(async () => button('settings.sources.configModal.save')!.click());

    expect(document.body.textContent).toContain(
      'settings.sources.configModal.reingestRequired',
    );
    expect(document.body.querySelector('#reingest-remove-manual')).toBeNull();
  });

  it('says how many chunks the option removes and how many no current file holds', async () => {
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        requires_reingest: true,
        manual_chunks: { total: 4, unattached: 3 },
      }),
    });
    const upload = doc({ type: 'local', config: { parsing: { ocr: 'off' } } });
    await render(upload, 'paid');
    await act(async () => ocrSwitch()!.click());
    await act(async () => button('settings.sources.configModal.save')!.click());

    const option = document.body.querySelector<HTMLButtonElement>(
      '#reingest-remove-manual',
    )!;
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.removeManualChunksCount(4)',
    );
    const hint = document.getElementById(
      option.getAttribute('aria-describedby')!,
    );
    expect(hint?.textContent).toBe(
      'settings.sources.configModal.removeManualChunksHint(4) settings.sources.configModal.removeManualChunksUnattached(3)',
    );
    await act(async () => option.click());
    await act(async () => button('settings.sources.reingest')!.click());
    expect(onReingest).toHaveBeenCalledWith(upload, { removeManual: true });
  });

  it('a chunking change saved with it keeps the chunking prompt', async () => {
    updateSourceConfig.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        requires_reingest: true,
        reingest_for_ocr: true,
      }),
    });
    await render(
      doc({ type: 'local', config: { parsing: { ocr: 'off' } } }),
      'paid',
    );
    await act(async () => ocrSwitch()!.click());
    await act(async () => button('settings.sources.configModal.save')!.click());
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.reingestRequired',
    );
  });
});

// The modal stays mounted from one source to the next, so a save can land
// after it was closed (Escape is not blocked while saving) and reopened on
// another source.
describe('SourceConfigModal: a save that lands after another source opened', () => {
  let container: HTMLDivElement;
  let root: Root;
  const onReingest = vi.fn();
  const setModalState = vi.fn();
  const onEnableGraphRAG = vi.fn();
  const onSaved = vi.fn();

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    vi.clearAllMocks();
  });

  const draw = (state: 'ACTIVE' | 'INACTIVE', document: Doc | null) =>
    act(async () => {
      root.render(
        <SourceConfigModal
          modalState={state}
          setModalState={setModalState}
          document={document}
          onReingest={onReingest}
          onEnableGraphRAG={onEnableGraphRAG}
          onSaved={onSaved}
          sourceOcr="paid"
        />,
      );
    });
  const button = (label: string) =>
    Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent === label,
    );

  const a = doc({ id: 'A', name: 'A', type: 'local', config: {} });
  const b = doc({ id: 'B', name: 'B', type: 'local' });

  /** Saves A's OCR switch, then opens B before the answer comes back. */
  const saveAThenOpenB = async (answer: {
    ok: boolean;
    status?: number;
    body: Record<string, unknown>;
  }) => {
    let resolve: (value: unknown) => void = () => undefined;
    updateSourceConfig.mockReturnValue(
      new Promise((r) => {
        resolve = r;
      }),
    );
    await draw('ACTIVE', a);
    await act(async () =>
      document.body.querySelector<HTMLButtonElement>('#parsing-ocr')!.click(),
    );
    await act(async () => button('settings.sources.configModal.save')!.click());
    await draw('INACTIVE', null);
    await draw('ACTIVE', b);
    setModalState.mockClear();
    await act(async () =>
      resolve({
        ok: answer.ok,
        status: answer.status ?? 200,
        json: async () => answer.body,
      }),
    );
  };

  it("leaves B's form alone when A's save asks for a re-ingest, and reports the save as A's", async () => {
    await saveAThenOpenB({
      ok: true,
      body: { success: true, requires_reingest: true },
    });
    expect(document.body.textContent).not.toContain(
      'settings.sources.configModal.reingestRequired',
    );
    expect(button('settings.sources.reingest')).toBeUndefined();
    expect(onReingest).not.toHaveBeenCalled();
    expect(setModalState).not.toHaveBeenCalled();
    // B's form is still B's to edit and save.
    expect(button('settings.sources.configModal.save')).toBeDefined();
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onSaved.mock.calls[0][0].config.parsing).toEqual({ ocr: 'off' });
    expect(onSaved.mock.calls[0][1]).toBe(a);
  });

  it("does not close B's modal when A's save needs no re-ingest", async () => {
    await saveAThenOpenB({ ok: true, body: { success: true } });
    expect(setModalState).not.toHaveBeenCalled();
    expect(onSaved.mock.calls[0][1]).toBe(a);
  });

  /** Each config write: what it sent, and how to answer it. */
  const configWrites = () => {
    const writes: { body: unknown; answer: (value: unknown) => void }[] = [];
    updateSourceConfig.mockImplementation(
      (_id: string, body: unknown) =>
        new Promise((answer) => writes.push({ body, answer })),
    );
    return writes;
  };
  const ok = { ok: true, status: 200, json: async () => ({ success: true }) };
  const toggle = (id: string) =>
    act(async () =>
      document.body.querySelector<HTMLButtonElement>(id)!.click(),
    );
  const FOLLOW_UPS = 'settings.sources.retrievalOptions.retrieval.followUps';
  const pickFollowUp = async (search: string) => {
    await act(async () => {
      document.body.querySelector('#retrieval-rephrase')!.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
    });
    const option = Array.from(
      document.body.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((o) => o.textContent === `${FOLLOW_UPS}.${search}`)!;
    await act(async () => option.click());
  };
  const searchAsTyped = () => pickFollowUp('as_typed');
  const save = () =>
    act(async () => button('settings.sources.configModal.save')!.click());
  const setValue = (field: HTMLInputElement, value: string) => {
    Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  };
  const savedConfigs = () =>
    onSaved.mock.calls.map((call) => call[0].config).filter(Boolean);

  it("sends a later save's config only once an earlier save of the source has answered", async () => {
    const writes = configWrites();
    // The first save turns OCR off; its config write is still out.
    await draw('ACTIVE', a);
    await toggle('#parsing-ocr');
    await save();
    // Closed and opened again, A is saved with its follow-up questions searched
    // as typed instead.
    await draw('INACTIVE', null);
    await draw('ACTIVE', a);
    await searchAsTyped();
    await save();
    expect(writes).toHaveLength(1);
    expect(
      button('settings.sources.configModal.save')!.hasAttribute('disabled'),
    ).toBe(true);

    await act(async () => writes[0].answer(ok));
    expect(writes).toHaveLength(2);
    await act(async () => writes[1].answer(ok));
    // Written in the order saved, the server ends on the later config, and
    // so does the list.
    expect(savedConfigs().at(-1)).toEqual(writes[1].body);
    expect(writes[1].body).not.toEqual(writes[0].body);
  });

  it('saves follow-up questions searched with the previous one', async () => {
    const writes = configWrites();
    await draw('ACTIVE', a);
    await pickFollowUp('previous_question');
    await save();
    expect(writes).toHaveLength(1);
    expect(writes[0].body).toMatchObject({
      retrieval: { rephrase_query: true, rephrase_with: 'previous_question' },
    });
    await act(async () => writes[0].answer(ok));
    expect(savedConfigs()).toEqual([writes[0].body]);
  });

  it("sends a later save's config after an earlier one that failed", async () => {
    const writes = configWrites();
    await draw('ACTIVE', a);
    await toggle('#parsing-ocr');
    await save();
    await draw('INACTIVE', null);
    await draw('ACTIVE', a);
    await searchAsTyped();
    await save();
    await act(async () =>
      writes[0].answer({
        ok: false,
        status: 500,
        json: async () => ({ success: false }),
      }),
    );
    expect(writes).toHaveLength(2);
    await act(async () => writes[1].answer(ok));
    expect(savedConfigs()).toEqual([writes[1].body]);
  });

  /** Holds A's next rename until the returned function answers it. */
  const holdRename = () => {
    let answerRename: (value: unknown) => void = () => undefined;
    updateSource.mockReturnValueOnce(
      new Promise((r) => {
        answerRename = r;
      }),
    );
    return () =>
      act(async () =>
        answerRename({
          ok: true,
          status: 200,
          json: async () => ({ success: true, name: 'A renamed' }),
        }),
      );
  };
  /** Renames A and turns OCR off, then saves A again, searching as typed. */
  const renameAndSaveTwice = async () => {
    await draw('ACTIVE', a);
    await act(async () =>
      setValue(document.body.querySelector('input')!, 'A renamed'),
    );
    await toggle('#parsing-ocr');
    await save();
    await draw('INACTIVE', null);
    await draw('ACTIVE', a);
    await searchAsTyped();
    await save();
  };

  it("holds a later save's config until an earlier save's rename and config have answered", async () => {
    const answerRename = holdRename();
    const writes = configWrites();
    // The first save's rename is still out: nothing else of A is written.
    await renameAndSaveTwice();
    expect(writes).toHaveLength(0);

    await answerRename();
    expect(writes).toHaveLength(1);
    expect(writes[0].body).toMatchObject({ parsing: { ocr: 'off' } });
    await act(async () => writes[0].answer(ok));
    expect(writes).toHaveLength(2);
    await act(async () => writes[1].answer(ok));
    // Written in the order saved, the server ends on the later config, and
    // so does the list.
    expect(writes[1].body).not.toEqual(writes[0].body);
    expect(savedConfigs()).toEqual([writes[0].body, writes[1].body]);
  });

  it("reports an earlier save's rename and config before a later save's config", async () => {
    const answerRename = holdRename();
    updateSourceConfig.mockImplementation(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ success: true }),
    }));
    await renameAndSaveTwice();
    expect(updateSourceConfig).not.toHaveBeenCalled();

    await answerRename();
    expect(updateSourceConfig).toHaveBeenCalledTimes(2);
    const [earlier, later] = updateSourceConfig.mock.calls.map(
      (call) => call[1],
    );
    expect(onSaved.mock.calls.map((call) => call[0])).toEqual([
      { name: 'A renamed', description: undefined, config: earlier },
      { config: later },
    ]);
  });

  it("sends a later save's rename only once an earlier save's rename has answered", async () => {
    const answerRename = holdRename();
    updateSource.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ success: true, name: 'A again' }),
    });
    await draw('ACTIVE', a);
    await act(async () =>
      setValue(document.body.querySelector('input')!, 'A renamed'),
    );
    await save();
    await draw('INACTIVE', null);
    await draw('ACTIVE', a);
    await act(async () =>
      setValue(document.body.querySelector('input')!, 'A again'),
    );
    await save();
    expect(updateSource).toHaveBeenCalledTimes(1);

    await answerRename();
    expect(updateSource).toHaveBeenCalledTimes(2);
    expect(updateSource.mock.calls[1][1]).toEqual({ name: 'A again' });
    expect(onSaved.mock.calls.map((call) => call[0].name)).toEqual([
      'A renamed',
      'A again',
    ]);
  });

  it("shows A's refused save nowhere in B's form", async () => {
    await saveAThenOpenB({
      ok: false,
      status: 500,
      body: { success: false, message: 'A failed' },
    });
    expect(document.body.textContent).not.toContain('A failed');
    expect(
      document.body.querySelector('[role="alert"][data-slot="alert"]'),
    ).toBeNull();
  });
});

describe('SourceConfigModal first section, by kind', () => {
  let container: HTMLDivElement;
  let root: Root;
  const onSaved = vi.fn();
  const onSyncNow = vi.fn();
  const setModalState = vi.fn();

  const WEBSITE = {
    entries: [
      {
        url: 'https://docs.x.io/',
        mode: 'site',
        max_pages: 100,
        discovery: 'auto',
      },
      { url: 'https://github.com/a/b', mode: 'page' },
    ],
    skip: ['https://docs.x.io/changelog', 'https://docs.x.io/Deploying/*'],
    keep_links: false,
  };

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    service.getWebsite.mockResolvedValue({
      ok: true,
      json: async () => ({
        config: WEBSITE,
        sync_frequency: 'weekly',
        report: {
          sites: [{ url: 'https://docs.x.io/', limit_reached: true }],
        },
      }),
    });
    service.saveWebsite.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    });
    service.manageSync.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    });
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    vi.clearAllMocks();
  });

  const render = async (
    document: Doc,
    state: 'ACTIVE' | 'INACTIVE' = 'ACTIVE',
  ) => {
    await act(async () => {
      root.render(
        <SourceConfigModal
          modalState={state}
          setModalState={setModalState}
          document={document}
          onReingest={vi.fn()}
          onEnableGraphRAG={vi.fn()}
          onSaved={onSaved}
          onSyncNow={onSyncNow}
        />,
      );
    });
  };

  const buttons = () => Array.from(document.body.querySelectorAll('button'));
  const button = (label: string) =>
    buttons().find((b) => b.textContent === label);
  const scheduleTrigger = () =>
    document.body.querySelector<HTMLButtonElement>(
      'button[role="combobox"][data-testid="source-schedule"]',
    );

  const pickSchedule = async (value: string) => {
    await act(async () => {
      scheduleTrigger()!.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          pointerType: 'mouse',
        }),
      );
    });
    const option = Array.from(
      document.body.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((o) => o.textContent === `settings.sources.syncFrequency.${value}`)!;
    await act(async () => option.click());
  };

  it.each<[string, Partial<Doc>]>([
    ['an upload', {}],
    [
      'a viewer',
      {
        type: 's3',
        connectionId: 'conn-1',
        syncFrequency: 'daily',
        access: 'viewer',
        allowed_actions: ['use', 'view_config'],
      },
    ],
    [
      'a wiki, even with a leftover schedule',
      { type: 'url', syncFrequency: 'weekly', config: { kind: 'wiki' } },
    ],
  ])('%s: no schedule and no Sync now', async (_, fields) => {
    await render(doc(fields));
    expect(scheduleTrigger()).toBeNull();
    expect(button('settings.sources.syncNow')).toBeUndefined();
  });

  it('a synced source keeps its schedule here and saves it', async () => {
    await render(
      doc({ type: 's3', connectionId: 'conn-1', syncFrequency: 'daily' }),
    );
    expect(scheduleTrigger()?.textContent).toBe(
      'settings.sources.syncFrequency.daily',
    );
    await pickSchedule('weekly');
    await act(async () => button('settings.sources.configModal.save')!.click());
    expect(service.manageSync).toHaveBeenCalledWith(
      { source_id: 'src-1', sync_frequency: 'weekly' },
      null,
    );
    // Only the schedule changed: the config isn't written.
    expect(updateSourceConfig).not.toHaveBeenCalled();
    expect(onSaved).toHaveBeenCalledWith(
      { syncFrequency: 'weekly' },
      expect.objectContaining({ id: 'src-1' }),
    );
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
  });

  /** Holds each call of `request` until its answer function is called. */
  const holdEach = (request: ReturnType<typeof vi.fn>) => {
    const answers: (() => Promise<void>)[] = [];
    request.mockImplementation(
      () =>
        new Promise((answer) =>
          answers.push(() =>
            act(async () =>
              answer({ ok: true, json: async () => ({ success: true }) }),
            ),
          ),
        ),
    );
    return answers;
  };
  const saveButton = () => button('settings.sources.configModal.save')!;

  it('sends a later schedule save only once an earlier save of the source has answered', async () => {
    const answers = holdEach(service.manageSync);
    const synced = doc({
      type: 's3',
      connectionId: 'conn-1',
      syncFrequency: 'daily',
    });
    await render(synced);
    await pickSchedule('weekly');
    await act(async () => saveButton().click());
    // Closed while the save is out, opened again and saved with another
    // schedule.
    await render(synced, 'INACTIVE');
    await render(synced);
    await pickSchedule('monthly');
    await act(async () => saveButton().click());
    expect(service.manageSync).toHaveBeenCalledTimes(1);

    await answers[0]();
    expect(service.manageSync).toHaveBeenCalledTimes(2);
    await answers[1]();
    // Written in the order saved, the server ends on the later schedule,
    // and so does the list.
    expect(
      service.manageSync.mock.calls.map((call) => call[0].sync_frequency),
    ).toEqual(['weekly', 'monthly']);
    expect(onSaved.mock.calls.map((call) => call[0])).toEqual([
      { syncFrequency: 'weekly' },
      { syncFrequency: 'monthly' },
    ]);
  });

  it('sends a later website save only once an earlier save of the source has answered', async () => {
    const answers = holdEach(service.saveWebsite);
    const site = doc({
      website: { hosts: ['docs.x.io'], pages: 9 },
      syncFrequency: 'weekly',
    });
    await render(site);
    await pickSchedule('daily');
    await act(async () => button('settings.sources.website.restore')!.click());
    await act(async () => saveButton().click());
    await render(site, 'INACTIVE');
    await render(site);
    const removes = buttons().filter((b) =>
      b
        .getAttribute('aria-label')
        ?.startsWith('settings.sources.website.removeFromList'),
    );
    await act(async () => removes[1].click());
    await act(async () => saveButton().click());
    expect(service.saveWebsite).toHaveBeenCalledTimes(1);

    await answers[0]();
    expect(service.saveWebsite).toHaveBeenCalledTimes(2);
    await answers[1]();
    const [earlier, later] = service.saveWebsite.mock.calls.map(
      (call) => call[0],
    );
    expect(earlier.entries).toEqual(WEBSITE.entries);
    expect(earlier.sync_frequency).toBe('daily');
    expect(later.entries).toEqual([WEBSITE.entries[0]]);
    // The second opening still loaded Weekly. Removing a page must leave
    // the first save's Daily in place, both on the server and in the list.
    expect(later).not.toHaveProperty('sync_frequency');
    expect(onSaved.mock.calls.map((call) => call[0])).toEqual([
      { syncFrequency: 'daily' },
    ]);
  });

  it.each([
    [400, 'wiki', 'settings.sources.website.wikiSource'],
    [400, 'bad_sync_frequency', 'settings.sources.website.badSyncFrequency'],
    [500, undefined, 'settings.sources.errors.syncFrequency'],
  ])(
    'keeps a refused schedule change in the dialog, saying why (%s %s)',
    async (status, code, key) => {
      service.manageSync.mockResolvedValue({
        ok: false,
        status,
        json: async () => ({ success: false, code, error: 'English' }),
      });
      await render(doc({ type: 'github', syncFrequency: 'daily' }));
      await pickSchedule('monthly');
      await act(async () =>
        button('settings.sources.configModal.save')!.click(),
      );
      expect(document.body.textContent).toContain(key);
      expect(document.body.textContent).not.toContain('English');
      expect(onSaved).not.toHaveBeenCalled();
      expect(setModalState).not.toHaveBeenCalledWith('INACTIVE');
    },
  );

  describe("a team's source on an account connected for the team", () => {
    const TEAM_SOURCE = {
      type: 'connector:file',
      connectionId: 'team-conn',
      syncFrequency: 'daily',
      allowed_actions: ['use', 'edit', 'view_config'],
    };
    const inTeam = (
      role: 'owner' | 'admin' | 'editor',
      connection: Record<string, unknown> | null,
    ) => {
      redux.state = {
        preference: { token: null },
        workspace: {
          current: 't1',
          workspaces: [{ id: 't1', kind: 'team', name: 'Ops', role }],
        },
        connectors: {
          connections: [],
          teams: {
            t1: {
              catalog: [],
              connections: connection
                ? [{ id: 'team-conn', owner: 'team', ...connection }]
                : [],
              loaded: true,
              failed: false,
              latestRequestId: null,
            },
          },
        },
      };
    };
    afterEach(() => {
      redux.state = null;
    });

    // Its schedule spends the allowance of whoever connected the account,
    // so only Admins set it; an Editor still syncs it now (and pays).
    it('leaves the schedule to Admins, and an Editor still syncs it now', async () => {
      inTeam('editor', { allowed_actions: ['view', 'sync'] });
      await render(doc(TEAM_SOURCE));
      expect(scheduleTrigger()).toBeNull();
      await act(async () => button('settings.sources.syncNow')!.click());
      expect(onSyncNow).toHaveBeenCalled();
    });

    it('lets an Admin set the schedule', async () => {
      inTeam('admin', { allowed_actions: ['view', 'sync', 'manage'] });
      await render(doc(TEAM_SOURCE));
      expect(scheduleTrigger()?.textContent).toBe(
        'settings.sources.syncFrequency.daily',
      );
    });

    it.each([
      ['editor', false],
      ['admin', true],
    ] as const)(
      "goes by the role while the team's list is loading (%s)",
      async (role, shown) => {
        inTeam(role, null);
        await render(doc(TEAM_SOURCE));
        expect(!!scheduleTrigger()).toBe(shown);
      },
    );

    it('words a refused schedule change about the team account', async () => {
      inTeam('admin', { allowed_actions: ['view', 'sync', 'manage'] });
      service.manageSync.mockResolvedValue({
        ok: false,
        status: 403,
        json: async () => ({
          success: false,
          error: 'connection_admin_required',
          message: 'English',
        }),
      });
      await render(doc(TEAM_SOURCE));
      await pickSchedule('weekly');
      await act(async () =>
        button('settings.sources.configModal.save')!.click(),
      );
      expect(document.body.textContent).toContain(
        'settings.connectors.team.errors.adminRequired',
      );
      expect(document.body.textContent).not.toContain('English');
    });
  });

  it('runs Sync now from the footer of a synced source', async () => {
    await render(doc({ type: 'connector:file', syncFrequency: 'never' }));
    // The footer's Quiet extra, with Sync's glyph.
    const sync = button('settings.sources.syncNow')!;
    expect(sync.closest('[data-slot="modal-footer-start"]')).not.toBeNull();
    expect(sync.dataset.variant).toBe('ghost');
    expect(sync.querySelector('svg.lucide-refresh-cw')).not.toBeNull();
    await act(async () => sync.click());
    expect(onSyncNow).toHaveBeenCalled();
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
  });

  it('turns Sync now off while a sync of the source is still running', async () => {
    await act(async () => {
      root.render(
        <SourceConfigModal
          modalState="ACTIVE"
          setModalState={setModalState}
          document={doc({ type: 'connector:file', syncFrequency: 'never' })}
          onReingest={vi.fn()}
          onEnableGraphRAG={vi.fn()}
          onSaved={onSaved}
          onSyncNow={onSyncNow}
          syncing
        />,
      );
    });
    const sync = button('settings.sources.syncNow')!;
    expect(sync.disabled).toBe(true);
    await act(async () => sync.click());
    expect(onSyncNow).not.toHaveBeenCalled();
  });

  it('turns Sync now off while there are unsaved changes, and says why', async () => {
    await render(
      doc({ type: 's3', connectionId: 'conn-1', syncFrequency: 'daily' }),
    );
    expect(button('settings.sources.syncNow')!.disabled).toBe(false);
    await pickSchedule('weekly');
    const sync = button('settings.sources.syncNow')!;
    expect(sync.disabled).toBe(true);
    await act(async () => sync.click());
    expect(onSyncNow).not.toHaveBeenCalled();
    // The hint shows on the wrapper, which a disabled button can't be.
    await act(async () => sync.parentElement!.focus());
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.syncAfterSave',
    );
  });

  it('a website lists what it fetches and what it skips', async () => {
    await render(
      doc({
        website: { hosts: ['docs.x.io'], pages: 9 },
        syncFrequency: 'weekly',
      }),
    );
    const text = document.body.textContent ?? '';
    expect(text).toContain('docs.x.io');
    expect(text).toContain('github.com/a/b');
    expect(text).toContain('settings.sources.website.limitReached');
    expect(text).toContain('docs.x.io/changelog');
    expect(text).toContain('docs.x.io/Deploying/*');
    expect(button('settings.sources.syncNow')).toBeDefined();
  });

  const respectRobots = () =>
    document.body.querySelector<HTMLButtonElement>(
      'button[id$="-respect-robots"]',
    )!;
  const website = () =>
    doc({
      website: { hosts: ['docs.x.io'], pages: 9 },
      syncFrequency: 'weekly',
    });

  it('a website saved before the robots.txt setting shows it off, and saves it on', async () => {
    await render(website());
    expect(respectRobots().getAttribute('aria-checked')).toBe('false');
    expect(document.body.textContent).toContain(
      'settings.sources.website.respectRobotsHint',
    );
    expect(saveButton().disabled).toBe(true);
    await act(async () => respectRobots().click());
    await act(async () => saveButton().click());
    expect(service.saveWebsite).toHaveBeenCalledWith(
      { source_id: 'src-1', ...WEBSITE, respect_robots: true },
      null,
    );
  });

  const loadWebsite = (
    config: Record<string, unknown>,
    site: Record<string, unknown>,
  ) =>
    service.getWebsite.mockResolvedValue({
      ok: true,
      json: async () => ({
        config: { ...WEBSITE, ...config },
        sync_frequency: 'weekly',
        report: { sites: [{ url: 'https://docs.x.io/', ...site }] },
      }),
    });

  it('shows a stored robots.txt setting as on', async () => {
    loadWebsite({ respect_robots: true }, {});
    await render(website());
    expect(respectRobots().getAttribute('aria-checked')).toBe('true');
  });

  const SKIPPED = 'settings.sources.website.robotsSkipped';

  it('says on the site how many addresses robots.txt skipped, beside the page limit', async () => {
    loadWebsite({}, { robots_skipped: 14, limit_reached: true });
    await render(website());
    expect(document.body.textContent).toContain(
      `settings.sources.website.limitReached · ${SKIPPED}(14)`,
    );
  });

  const loadSites = (entries: object[], sites: object[]) =>
    service.getWebsite.mockResolvedValue({
      ok: true,
      json: async () => ({
        config: { ...WEBSITE, entries },
        sync_frequency: 'weekly',
        report: { sites },
      }),
    });
  const siteRows = () =>
    [...document.body.querySelectorAll('[data-slot="list-row"]')]
      .map((row) => row.textContent ?? '')
      .filter((text) => text.includes('siteSummary'));

  it.each([
    ['path_prefix', '/private/', '/public/'],
    ['max_pages', 5, 100],
    ['discovery', 'links', 'auto'],
    ['include_subdomains', true, false],
    ['sitemap_url', 'https://docs.x.io/a.xml', null],
  ])(
    'tells two crawls of one address apart by their %s',
    async (field, first, second) => {
      const site = {
        url: 'https://docs.x.io/',
        path_prefix: '',
        include_subdomains: false,
        discovery: 'auto',
        sitemap_url: null,
        max_pages: 100,
      };
      const crawls = [
        { ...site, [field]: first },
        { ...site, [field]: second },
      ];
      loadSites(
        crawls.map((crawl) => ({ ...crawl, mode: 'site' })),
        [
          { ...crawls[0], robots_skipped: 1, limit_reached: false },
          { ...crawls[1], robots_skipped: 0, limit_reached: true },
        ],
      );
      await render(website());
      const [one, two] = siteRows();
      expect(one).toContain(`${SKIPPED}(1)`);
      expect(one).not.toContain('limitReached');
      expect(two).not.toContain(SKIPPED);
      expect(two).toContain('limitReached');
    },
  );

  it.each([{ robots_skipped: 0 }, {}])(
    'says nothing of robots.txt when it skipped none (%o)',
    async (site) => {
      loadWebsite({}, site);
      await render(website());
      expect(document.body.textContent).toContain('docs.x.io');
      expect(document.body.textContent).not.toContain(SKIPPED);
    },
  );

  it('a website edit leaves a schedule set to Never in another tab alone', async () => {
    await render(
      doc({
        website: { hosts: ['docs.x.io'], pages: 9 },
        // The list is stale. The website settings loaded Weekly.
        syncFrequency: 'daily',
      }),
    );
    expect(scheduleTrigger()?.textContent).toBe(
      'settings.sources.syncFrequency.weekly',
    );
    // Another tab changes the schedule after this form loads.
    let stored = 'never';
    service.saveWebsite.mockImplementationOnce(async (data) => {
      if ('sync_frequency' in data) stored = data.sync_frequency;
      return { ok: true };
    });
    const removeButtons = () =>
      buttons().filter((b) =>
        b
          .getAttribute('aria-label')
          ?.startsWith('settings.sources.website.removeFromList'),
      );
    expect(removeButtons()[1].querySelector('.lucide-x')).not.toBeNull();
    await act(async () => removeButtons()[1].click());
    // The last entry left can't be removed.
    expect(removeButtons().every((b) => b.disabled)).toBe(true);
    await act(async () => button('settings.sources.website.restore')!.click());
    await act(async () => button('settings.sources.configModal.save')!.click());
    expect(service.saveWebsite).toHaveBeenCalledWith(
      {
        source_id: 'src-1',
        entries: [WEBSITE.entries[0]],
        skip: ['https://docs.x.io/Deploying/*'],
        keep_links: false,
        respect_robots: false,
      },
      null,
    );
    expect(stored).toBe('never');
    expect(onSaved).not.toHaveBeenCalled();
    expect(service.manageSync).not.toHaveBeenCalled();
    expect(updateSourceConfig).not.toHaveBeenCalled();
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
  });

  it('saves a deliberate website schedule change against the loaded settings', async () => {
    await render(
      doc({
        website: { hosts: ['docs.x.io'], pages: 9 },
        syncFrequency: 'never',
      }),
    );
    await pickSchedule('never');
    await act(async () => saveButton().click());
    expect(service.saveWebsite).toHaveBeenCalledWith(
      {
        source_id: 'src-1',
        ...WEBSITE,
        respect_robots: false,
        sync_frequency: 'never',
      },
      null,
    );
    expect(service.manageSync).not.toHaveBeenCalled();
    expect(updateSourceConfig).not.toHaveBeenCalled();
    expect(onSaved).toHaveBeenCalledWith(
      { syncFrequency: 'never' },
      expect.objectContaining({ id: 'src-1' }),
    );
    expect(setModalState).toHaveBeenCalledWith('INACTIVE');
  });

  it("names each row's buttons by its address", async () => {
    await render(
      doc({
        website: { hosts: ['docs.x.io'], pages: 9 },
        syncFrequency: 'weekly',
      }),
    );
    const labels = buttons().map((b) => b.getAttribute('aria-label'));
    expect(labels).toContain(
      'settings.sources.website.removeFromList docs.x.io',
    );
    expect(labels).toContain(
      'settings.sources.website.removeFromList github.com/a/b',
    );
    expect(labels).toContain(
      'settings.sources.website.restoreAddress docs.x.io/changelog',
    );
    expect(labels).toContain(
      'settings.sources.website.restoreAddress docs.x.io/Deploying/*',
    );
  });

  it('draws an entry listed twice as two rows without a key clash', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    service.getWebsite.mockResolvedValue({
      ok: true,
      json: async () => ({
        config: {
          ...WEBSITE,
          entries: [...WEBSITE.entries, WEBSITE.entries[1]],
          skip: [...WEBSITE.skip, WEBSITE.skip[0]],
        },
        sync_frequency: 'weekly',
      }),
    });
    await render(
      doc({
        website: { hosts: ['docs.x.io'], pages: 9 },
        syncFrequency: 'weekly',
      }),
    );
    const removes = buttons().filter((b) =>
      b
        .getAttribute('aria-label')
        ?.startsWith('settings.sources.website.removeFromList'),
    );
    expect(removes).toHaveLength(3);
    expect(
      error.mock.calls.some((call) => String(call[0]).includes('same key')),
    ).toBe(false);
    error.mockRestore();
  });

  const saveEdited = async () => {
    await render(
      doc({
        website: { hosts: ['docs.x.io'], pages: 9 },
        syncFrequency: 'weekly',
      }),
    );
    await act(async () => button('settings.sources.website.restore')!.click());
    await act(async () => button('settings.sources.configModal.save')!.click());
  };

  const SAVE_FAILED = 'settings.sources.website.saveFailed';

  it.each([
    [
      400,
      { code: 'wiki', error: 'A wiki…' },
      'settings.sources.website.wikiSource',
    ],
    // A new address with credentials or a host the server won't fetch.
    [
      400,
      {
        code: 'invalid_address',
        url: 'https://user:pw@docs.x.io/',
        error: "Entry 'https://user:pw@docs.x.io/' is not a web address",
      },
      'settings.sources.website.invalidAddress',
    ],
    [
      400,
      { success: false, error: 'A source fetches from up to 20 sites' },
      'A source fetches from up to 20 sites',
    ],
    // A save that breaks says only that it failed.
    [500, { success: false }, SAVE_FAILED],
  ])(
    'a refused website save says why (%s %o)',
    async (status, body, message) => {
      service.saveWebsite.mockResolvedValue({
        ok: false,
        status,
        json: async () => body,
      });
      await saveEdited();
      const text = document.body.textContent;
      expect(text).toContain(message);
      if (message !== SAVE_FAILED) expect(text).not.toContain(SAVE_FAILED);
      expect(setModalState).not.toHaveBeenCalledWith('INACTIVE');
    },
  );
});

describe('SourceConfigModal name and description', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    updateSource.mockReset();
    updateSourceConfig.mockReset();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const render = async (document: Doc, onSaved = vi.fn()) => {
    await act(async () => {
      root.render(
        <SourceConfigModal
          modalState="ACTIVE"
          setModalState={vi.fn()}
          document={document}
          onReingest={vi.fn()}
          onEnableGraphRAG={vi.fn()}
          onSaved={onSaved}
        />,
      );
    });
    return onSaved;
  };

  const setValue = (
    field: HTMLInputElement | HTMLTextAreaElement,
    value: string,
  ) => {
    const proto =
      field instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  };
  const nameField = () =>
    document.body.querySelector<HTMLInputElement>('input')!;
  const descriptionField = () =>
    document.body.querySelector<HTMLTextAreaElement>('textarea')!;
  const save = () =>
    Array.from(document.body.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.sources.configModal.save',
    )!;

  it('renames and describes a source, saving only the details', async () => {
    updateSource.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        name: 'Signed contracts',
        description: 'Every signed customer contract.',
      }),
    });
    const onSaved = await render(doc({ description: null }));
    await act(async () => setValue(nameField(), ' Signed contracts '));
    await act(async () =>
      setValue(descriptionField(), 'Every signed customer contract.'),
    );
    await act(async () => save().click());
    expect(updateSource).toHaveBeenCalledWith(
      'src-1',
      {
        name: 'Signed contracts',
        description: 'Every signed customer contract.',
      },
      null,
    );
    expect(updateSourceConfig).not.toHaveBeenCalled();
    expect(onSaved).toHaveBeenCalledWith(
      {
        name: 'Signed contracts',
        description: 'Every signed customer contract.',
      },
      expect.objectContaining({ id: 'src-1' }),
    );
  });

  it('an empty name cannot be saved', async () => {
    await render(doc({}));
    await act(async () => setValue(nameField(), '   '));
    expect(save().disabled).toBe(true);
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.nameRequired',
    );
  });

  it('a refused save says so and keeps the modal open', async () => {
    updateSource.mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => ({ success: false }),
    });
    const onSaved = await render(doc({}));
    await act(async () => setValue(descriptionField(), 'Notes'));
    await act(async () => save().click());
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.errors.detailsFailed',
    );
    expect(onSaved).not.toHaveBeenCalled();
  });

  const threshold = () =>
    document.body.querySelector<HTMLInputElement>(
      '#retrieval-score-threshold',
    )!;
  const renamed = {
    ok: true,
    json: async () => ({
      success: true,
      name: 'Signed contracts',
      description: '',
    }),
  };

  it('reports a saved rename when a later request of the save throws', async () => {
    updateSource.mockResolvedValue(renamed);
    updateSourceConfig.mockRejectedValue(new TypeError('Failed to fetch'));
    const onSaved = await render(doc({}));
    await act(async () => setValue(nameField(), 'Signed contracts'));
    await act(async () => setValue(threshold(), '0.5'));
    await act(async () => save().click());
    expect(document.body.textContent).toContain(
      'settings.sources.configModal.errors.saveFailed',
    );
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onSaved).toHaveBeenCalledWith(
      {
        name: 'Signed contracts',
        description: '',
      },
      expect.objectContaining({ id: 'src-1' }),
    );
  });

  it('compares a retry with the name it saved, not the one it opened with', async () => {
    updateSource.mockResolvedValue(renamed);
    updateSourceConfig.mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => ({ success: false }),
    });
    // The caller keeps passing the source as it opened.
    await render(doc({}));
    await act(async () => setValue(nameField(), 'Signed contracts'));
    await act(async () => setValue(threshold(), '0.5'));
    await act(async () => save().click());
    expect(updateSource).toHaveBeenCalledTimes(1);

    // Renamed back: the source is called "Signed contracts" now.
    await act(async () => setValue(nameField(), 'Contracts'));
    await act(async () => save().click());
    expect(updateSource).toHaveBeenCalledTimes(2);
    expect(updateSource.mock.calls[1][1]).toEqual({ name: 'Contracts' });
  });

  it('a viewer sees the details greyed, with no Save', async () => {
    await render(
      doc({
        description: 'Read me',
        access: 'viewer',
        allowed_actions: ['use', 'view_config'],
      }),
    );
    expect(nameField().disabled).toBe(true);
    expect(descriptionField().value).toBe('Read me');
    expect(save()).toBeUndefined();
  });
});
