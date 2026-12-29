import { describe, expect, it } from 'vitest';

import { SourceConfig } from '../../models/misc';
import {
  availableRetrievers,
  configToOptions,
  followUpSearchOf,
  followUpSearchPatch,
  optionsToConfig,
  isPrescreenConfigValid,
  chunkingChanged,
  retrieverRowHidden,
  scoreThresholdHidden,
  sourceHasFileLinks,
  sourceOcrMode,
  sourceReadsFiles,
  DEFAULT_RETRIEVAL_OPTIONS,
  MAX_CHUNK_TOKENS,
  NO_DECISION_FEATURES,
  RetrievalOptionsValue,
  decisionFeatures,
  relevancePreset,
  strictnessOf,
  withStrictness,
} from './RetrievalOptions';

const clone = (v: RetrievalOptionsValue): RetrievalOptionsValue =>
  JSON.parse(JSON.stringify(v));

describe('configToOptions (lenient read)', () => {
  it('defaults a source to 6 chunks, the backend default', () => {
    // Equal to the backend's RetrievalConfig default, so a new upload is not
    // read as a per-source override.
    expect(DEFAULT_RETRIEVAL_OPTIONS.retrieval.chunks).toBe(6);
    expect(configToOptions(undefined).retrieval.chunks).toBe(6);
  });

  it('returns all defaults for an absent config', () => {
    expect(configToOptions(undefined)).toEqual(DEFAULT_RETRIEVAL_OPTIONS);
  });

  it('returns all defaults for an empty legacy config', () => {
    expect(configToOptions({} as SourceConfig)).toEqual(
      DEFAULT_RETRIEVAL_OPTIONS,
    );
  });

  it('fills missing fields while honoring provided ones', () => {
    const opts = configToOptions({
      chunking: { strategy: 'recursive' },
      retrieval: { chunks: 5 },
    } as SourceConfig);
    expect(opts.chunking.strategy).toBe('recursive');
    expect(opts.chunking.max_tokens).toBe(1250); // default preserved
    expect(opts.retrieval.chunks).toBe(5);
    expect(opts.retrieval.exposure).toBe('prefetch'); // default preserved
    expect(opts.retrieval.prescreen.enabled).toBe(false);
  });

  it('clamps an over-limit stored chunk size', () => {
    const opts = configToOptions({
      chunking: { max_tokens: 100_000 },
    } as SourceConfig);
    expect(opts.chunking.max_tokens).toBe(MAX_CHUNK_TOKENS);
  });

  it('marks prescreen enabled when the stored object is present', () => {
    const opts = configToOptions({
      retrieval: {
        prescreen: { candidate_k: 50, model: 'm', batch_size: 5, max_keep: 9 },
      },
    } as SourceConfig);
    expect(opts.retrieval.prescreen.enabled).toBe(true);
    expect(opts.retrieval.prescreen.candidate_k).toBe(50);
    expect(opts.retrieval.prescreen.max_keep).toBe(9);
  });
});

describe('optionsToConfig (write path)', () => {
  it('emits the carried kind and a full shape', () => {
    const cfg = optionsToConfig(DEFAULT_RETRIEVAL_OPTIONS);
    expect(cfg.kind).toBe('classic');
    expect(cfg.chunking).toBeDefined();
    expect(cfg.retrieval).toBeDefined();
    expect(cfg.graph).toBeDefined();
  });

  it('preserves a non-classic kind (never downgrades a wiki source)', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.kind = 'wiki';
    expect(optionsToConfig(v).kind).toBe('wiki');
  });

  it('forces kind=graphrag when the graphrag retriever is chosen', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.kind = 'classic';
    v.retrieval.retriever = 'graphrag';
    expect(optionsToConfig(v).kind).toBe('graphrag');
  });

  it('clamps an over-limit chunk size before serializing', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.chunking.max_tokens = 100_000;
    expect(optionsToConfig(v).chunking?.max_tokens).toBe(MAX_CHUNK_TOKENS);
  });

  it('round-trips the graph config including model and max_chunks', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.kind = 'graphrag';
    v.retrieval.retriever = 'graphrag';
    v.graph = { extraction_model: 'gpt-x', max_chunks: 50 };
    const cfg = optionsToConfig(v);
    expect(cfg.graph).toEqual({
      extraction_model: 'gpt-x',
      max_chunks: 50,
    });
    expect(configToOptions(cfg)).toEqual(v);
  });

  it('normalizes a whitespace extraction model to null', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.graph.extraction_model = '  ';
    expect(optionsToConfig(v).graph?.extraction_model).toBe(null);
  });

  it('nests prescreen to null when disabled', () => {
    expect(
      optionsToConfig(DEFAULT_RETRIEVAL_OPTIONS).retrieval?.prescreen,
    ).toBe(null);
  });

  it('serializes prescreen object when enabled and trims/normalizes model', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.retrieval.prescreen = {
      enabled: true,
      candidate_k: 30,
      model: '  ', // whitespace -> null
      batch_size: 7,
      max_keep: 6,
    };
    const ps = optionsToConfig(v).retrieval?.prescreen;
    expect(ps).not.toBe(null);
    expect(ps?.model).toBe(null);
    expect(ps?.candidate_k).toBe(30);

    v.retrieval.prescreen.model = '  gpt-x  ';
    expect(optionsToConfig(v).retrieval?.prescreen?.model).toBe('gpt-x');
  });
});

describe('round-trip configToOptions(optionsToConfig(x)) == x', () => {
  it('round-trips the default (prescreen disabled)', () => {
    expect(configToOptions(optionsToConfig(DEFAULT_RETRIEVAL_OPTIONS))).toEqual(
      DEFAULT_RETRIEVAL_OPTIONS,
    );
  });

  it('round-trips a fully-customized canonical value', () => {
    const v: RetrievalOptionsValue = {
      kind: 'classic',
      chunking: {
        strategy: 'parent_child',
        max_tokens: 800,
        min_tokens: 50,
        duplicate_headers: true,
      },
      retrieval: {
        retriever: 'classic',
        exposure: 'agentic_tool',
        chunks: 3,
        score_threshold: 0.25,
        rephrase_query: false,
        rephrase_with: 'previous_question',
        show_links: false,
        prescreen: {
          enabled: true,
          candidate_k: 50,
          model: 'gpt-x',
          batch_size: 5,
          max_keep: 10,
        },
        reranker: { mode: 'off', min_relevance: 0.3, candidate_k: null },
        graph: {
          seed_strategy: 'relationships',
          passage_nodes: false,
          blend_vector: false,
        },
      },
      graph: {
        extraction_model: null,
        max_chunks: null,
      },
      parsing: {
        ocr: 'off',
      },
    };
    expect(configToOptions(optionsToConfig(v))).toEqual(v);
  });

  it('reads an older row as rewritten by the model, and sends both fields', () => {
    const older = configToOptions({ retrieval: { rephrase_query: true } });
    expect(older.retrieval.rephrase_with).toBe('model');
    expect(followUpSearchOf(older.retrieval)).toBe('model');
    expect(optionsToConfig(older).retrieval).toMatchObject({
      rephrase_query: true,
      rephrase_with: 'model',
    });
    // Off wins over what it would search with.
    const off = configToOptions({
      retrieval: { rephrase_query: false, rephrase_with: 'previous_question' },
    });
    expect(followUpSearchOf(off.retrieval)).toBe('as_typed');
  });

  it('keeps what a follow-up is searched with while it is searched as typed', () => {
    expect(followUpSearchPatch('previous_question')).toEqual({
      rephrase_query: true,
      rephrase_with: 'previous_question',
    });
    expect(followUpSearchPatch('model')).toEqual({
      rephrase_query: true,
      rephrase_with: 'model',
    });
    expect(followUpSearchPatch('as_typed')).toEqual({ rephrase_query: false });
  });

  it('shows file links unless the source turned them off', () => {
    expect(configToOptions(undefined).retrieval.show_links).toBe(true);
    const off = configToOptions({
      retrieval: { show_links: false },
    } as SourceConfig);
    expect(off.retrieval.show_links).toBe(false);
    expect(optionsToConfig(off).retrieval?.show_links).toBe(false);
  });

  it('offers file links only for source types whose chunks carry one', () => {
    for (const linked of [
      'website',
      'url',
      'crawler',
      'sitemap',
      'github',
      'reddit',
      'linear',
      'google_drive',
      'share_point',
      'confluence',
    ]) {
      expect(sourceHasFileLinks(linked)).toBe(true);
    }
    // A bucket's key, an uploaded file and a wiki page have no web link.
    for (const unlinked of ['s3', 'local', 'local_file', 'wiki', undefined]) {
      expect(sourceHasFileLinks(unlinked)).toBe(false);
    }
  });

  it('round-trips a custom relevance filter', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.retrieval.reranker = {
      mode: 'filter',
      min_relevance: 0.25,
      candidate_k: 30,
    };
    expect(configToOptions(optionsToConfig(v))).toEqual(v);
  });
});

describe('graph retrieval options', () => {
  it('defaults to the measured-best configuration', () => {
    expect(DEFAULT_RETRIEVAL_OPTIONS.retrieval.graph).toEqual({
      seed_strategy: 'entities',
      passage_nodes: true,
      blend_vector: true,
    });
  });

  it('fills the defaults for a source saved before the options existed', () => {
    const opts = configToOptions({ retrieval: { retriever: 'graphrag' } });
    expect(opts.retrieval.graph).toEqual(
      DEFAULT_RETRIEVAL_OPTIONS.retrieval.graph,
    );
  });

  it('honors stored options and fills only the missing ones', () => {
    const opts = configToOptions({
      retrieval: { graph: { seed_strategy: 'relationships' } },
    });
    expect(opts.retrieval.graph).toEqual({
      seed_strategy: 'relationships',
      passage_nodes: true,
      blend_vector: true,
    });
  });

  it('writes the options into the retrieval block', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.retrieval.graph.blend_vector = false;
    expect(optionsToConfig(v).retrieval?.graph).toEqual({
      seed_strategy: 'entities',
      passage_nodes: true,
      blend_vector: false,
    });
  });
});

describe('isPrescreenConfigValid', () => {
  const withPrescreen = (
    chunks: number,
    candidate_k: number,
    max_keep: number,
  ): RetrievalOptionsValue => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.retrieval.chunks = chunks;
    v.retrieval.prescreen = {
      enabled: true,
      candidate_k,
      model: null,
      batch_size: 10,
      max_keep,
    };
    return v;
  };

  it('is always valid when prescreen is disabled', () => {
    expect(isPrescreenConfigValid(DEFAULT_RETRIEVAL_OPTIONS)).toBe(true);
  });

  it('rejects candidate_k < chunks', () => {
    expect(isPrescreenConfigValid(withPrescreen(5, 3, 3))).toBe(false);
  });

  it('rejects max_keep > candidate_k', () => {
    expect(isPrescreenConfigValid(withPrescreen(2, 10, 15))).toBe(false);
  });

  it('accepts a consistent config', () => {
    expect(isPrescreenConfigValid(withPrescreen(2, 40, 8))).toBe(true);
  });
});

describe('relevance settings', () => {
  const withReranker = (
    reranker: RetrievalOptionsValue['retrieval']['reranker'],
  ): RetrievalOptionsValue => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.retrieval.reranker = reranker;
    return v;
  };

  it.each([
    [null, 'off'],
    [{ type: 'decision' as const }, 'reorder'],
    [{ type: 'decision' as const, min_relevance: 0 }, 'reorder'],
    [{ type: 'decision' as const, min_relevance: 0.3 }, 'filter'],
  ])('reads reranker %j as %s', (reranker, mode) => {
    const opts = configToOptions({ retrieval: { reranker } });
    expect(opts.retrieval.reranker.mode).toBe(mode);
  });

  it('writes each mode back as the backend stores it', () => {
    const v = withReranker({ mode: 'off', min_relevance: 0.5, candidate_k: 9 });
    expect(optionsToConfig(v).retrieval?.reranker).toBe(null);
    v.retrieval.reranker.mode = 'reorder';
    expect(optionsToConfig(v).retrieval?.reranker).toEqual({
      type: 'decision',
      min_relevance: null,
      candidate_k: 9,
    });
    v.retrieval.reranker.mode = 'filter';
    expect(optionsToConfig(v).retrieval?.reranker).toEqual({
      type: 'decision',
      min_relevance: 0.5,
      candidate_k: 9,
    });
  });

  it('keeps an unset candidate count unset, so the backend default applies', () => {
    const stored = { type: 'decision' as const, min_relevance: 0.1 };
    const reranker = optionsToConfig(
      configToOptions({ retrieval: { reranker: stored } }),
    ).retrieval?.reranker;
    expect(reranker).toEqual({ ...stored, candidate_k: null });
  });

  it.each([
    [0.1, 'loose'],
    [0.3, 'balanced'],
    [0.5, 'strict'],
    [0.25, null],
  ])('maps a minimum relevance of %s to the preset %s', (value, preset) => {
    expect(relevancePreset(value)).toBe(preset);
  });

  it('shows a stored value that matches no preset as custom', () => {
    const opts = configToOptions({
      retrieval: { reranker: { type: 'decision', min_relevance: 0.25 } },
    });
    expect(strictnessOf(opts)).toBe('custom');
    expect(opts.retrieval.reranker.min_relevance).toBe(0.25);
    expect(
      strictnessOf(withReranker({ ...opts.retrieval.reranker, mode: 'off' })),
    ).toBe('off');
    expect(
      strictnessOf(
        withReranker({ mode: 'filter', min_relevance: 0.5, candidate_k: null }),
      ),
    ).toBe('strict');
  });

  it('sets a strictness, and LLM screening goes off with any relevance', () => {
    const v = clone(DEFAULT_RETRIEVAL_OPTIONS);
    v.retrieval.prescreen.enabled = true;
    expect(withStrictness(v, 'off').retrieval.prescreen.enabled).toBe(true);
    const strict = withStrictness(v, 'strict');
    expect(strict.retrieval.reranker).toMatchObject({
      mode: 'filter',
      min_relevance: 0.5,
    });
    expect(strict.retrieval.prescreen.enabled).toBe(false);
    const reorder = withStrictness(strict, 'reorder');
    expect(reorder.retrieval.reranker.mode).toBe('reorder');
    // Back to a filter, the threshold it had is still there.
    expect(reorder.retrieval.reranker.min_relevance).toBe(0.5);
  });

  it('drops a stored prescreen backend: LLM screening is the only one', () => {
    const opts = configToOptions({
      retrieval: {
        prescreen: { candidate_k: 40, max_keep: 8, backend: 'llm' },
      } as SourceConfig['retrieval'],
    });
    expect(optionsToConfig(opts).retrieval?.prescreen).toEqual({
      candidate_k: 40,
      model: null,
      batch_size: 10,
      max_keep: 8,
    });
  });

  it('keeps a stored reranker through a save while the model is off', () => {
    const stored: SourceConfig = {
      retrieval: {
        reranker: { type: 'decision', min_relevance: 0.2, candidate_k: 30 },
      },
    };
    const retrieval = optionsToConfig(configToOptions(stored)).retrieval;
    expect(retrieval?.reranker).toEqual(stored.retrieval?.reranker);
  });

  it('offers relevance only where the operator turned the model on', () => {
    expect(decisionFeatures(undefined)).toEqual(NO_DECISION_FEATURES);
    expect(
      decisionFeatures({
        decision_available: false,
        decision_relevance_enabled: true,
      }),
    ).toEqual(NO_DECISION_FEATURES);
    expect(
      decisionFeatures({
        decision_available: true,
        decision_relevance_enabled: true,
      }),
    ).toEqual({ relevance: true });
  });
});

describe('chunkingChanged', () => {
  it('detects a chunking-group change', () => {
    const after = clone(DEFAULT_RETRIEVAL_OPTIONS);
    after.chunking.strategy = 'markdown';
    expect(chunkingChanged(DEFAULT_RETRIEVAL_OPTIONS, after)).toBe(true);
  });

  it('ignores a retrieval-only change', () => {
    const after = clone(DEFAULT_RETRIEVAL_OPTIONS);
    after.retrieval.chunks = 9;
    after.retrieval.rephrase_query = false;
    expect(chunkingChanged(DEFAULT_RETRIEVAL_OPTIONS, after)).toBe(false);
  });
});

describe('availableRetrievers', () => {
  it('always offers classic', () => {
    expect(availableRetrievers('classic', false, false)).toEqual(['classic']);
  });

  it('hides hybrid when unavailable and not already selected', () => {
    expect(availableRetrievers('classic', false, false)).not.toContain(
      'hybrid',
    );
  });

  it('shows hybrid when available', () => {
    expect(availableRetrievers('classic', true, false)).toContain('hybrid');
  });

  it('shows hybrid when already selected even if unavailable', () => {
    expect(availableRetrievers('hybrid', false, false)).toContain('hybrid');
  });

  it('hides graphrag when unavailable and not already selected', () => {
    expect(availableRetrievers('classic', false, false)).not.toContain(
      'graphrag',
    );
  });

  it('shows graphrag when available', () => {
    expect(availableRetrievers('classic', false, true)).toContain('graphrag');
  });

  it('shows graphrag when already selected even if unavailable', () => {
    expect(availableRetrievers('graphrag', false, false)).toContain('graphrag');
  });
});

describe('scoreThresholdHidden', () => {
  it('shows the threshold for the classic retriever', () => {
    expect(scoreThresholdHidden('classic')).toBe(false);
  });

  it('hides the threshold for hybrid, not for graphrag, which applies it', () => {
    expect(scoreThresholdHidden('hybrid')).toBe(true);
    expect(scoreThresholdHidden('graphrag')).toBe(false);
  });

  it('hides the threshold where the vector store has none', () => {
    expect(scoreThresholdHidden('classic', ['keyed_lookup'])).toBe(true);
    expect(scoreThresholdHidden('classic', ['score_threshold'])).toBe(false);
  });

  it('shows a set threshold wherever it is, so it can be cleared', () => {
    // A FAISS index of unit vectors applies a saved threshold though the
    // store declares no `score_threshold`.
    expect(scoreThresholdHidden('classic', ['keyed_lookup'], true)).toBe(false);
    expect(scoreThresholdHidden('hybrid', null, true)).toBe(false);
  });

  it('shows it while the store is unknown (an older backend)', () => {
    expect(scoreThresholdHidden('classic', null)).toBe(false);
    expect(scoreThresholdHidden('classic', undefined)).toBe(false);
  });
});

describe('retrieverRowHidden', () => {
  it('hides the picker where the store can run Classic only', () => {
    expect(retrieverRowHidden(['classic'], [])).toBe(true);
    expect(retrieverRowHidden(['classic'], ['score_threshold'])).toBe(true);
  });

  it('keeps it where there is another retriever to pick', () => {
    expect(retrieverRowHidden(['classic', 'hybrid'], [])).toBe(false);
    // A source already on Hybrid after a store change keeps the row.
    expect(retrieverRowHidden(['classic', 'hybrid'], ['score_threshold'])).toBe(
      false,
    );
  });

  it('keeps it while hybrid may still turn up', () => {
    // pgvector: the hybrid flag arrives with /api/config, after the store.
    expect(retrieverRowHidden(['classic'], ['keyword_search'])).toBe(false);
    // The store is unknown (an older backend, or not loaded yet).
    expect(retrieverRowHidden(['classic'], null)).toBe(false);
    expect(retrieverRowHidden(['classic'], undefined)).toBe(false);
  });
});

describe('parsing.ocr (read scanned pages and images)', () => {
  it('is on unless the source turned it off', () => {
    expect(configToOptions(undefined).parsing.ocr).toBe('auto');
    expect(configToOptions({}).parsing.ocr).toBe('auto');
    expect(configToOptions({ parsing: { ocr: 'off' } }).parsing.ocr).toBe(
      'off',
    );
  });

  it('is saved with the rest of the config, and round-trips', () => {
    expect(optionsToConfig(DEFAULT_RETRIEVAL_OPTIONS).parsing).toEqual({
      ocr: 'auto',
    });
    const off = clone(DEFAULT_RETRIEVAL_OPTIONS);
    off.parsing.ocr = 'off';
    expect(optionsToConfig(off).parsing).toEqual({ ocr: 'off' });
    expect(configToOptions(optionsToConfig(off))).toEqual(off);
  });

  it('is not a chunking change: nothing has to be re-ingested for it', () => {
    const off = clone(DEFAULT_RETRIEVAL_OPTIONS);
    off.parsing.ocr = 'off';
    expect(chunkingChanged(DEFAULT_RETRIEVAL_OPTIONS, off)).toBe(false);
  });

  it.each([
    ['local', true],
    ['connector:file', true],
    ['s3', true],
    [undefined, true],
    ['website', false],
    ['crawler', false],
    ['github', false],
    ['url', false],
    ['reddit', false],
  ])('applies to a %s source: %s', (type, applies) => {
    expect(sourceReadsFiles(type)).toBe(applies);
  });

  it.each([
    ['paid', 'paid'],
    ['free', 'free'],
    ['off', 'off'],
    [undefined, 'off'],
    ['something else', 'off'],
  ])("reads the deployment's OCR (%s) from /api/config as %s", (raw, mode) => {
    expect(sourceOcrMode({ source_ocr: raw })).toBe(mode);
  });
});
