"""Tests for SourceConfig parse/validation (lenient read, strict write)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from docsgpt.storage.db.source_config import (
    DEFAULT_CANDIDATE_K,
    RELEVANCE_OR_PRESCREEN,
    ChunkingConfig,
    GraphConfig,
    PreScreenConfig,
    RerankerConfig,
    RetrievalConfig,
    SourceConfig,
    validation_message,
)


@pytest.mark.unit
class TestParseLenient:
    def test_parse_empty_dict_is_all_defaults(self):
        cfg = SourceConfig.parse({})
        assert cfg == SourceConfig()
        assert cfg.kind == "classic"
        assert cfg.chunking == ChunkingConfig()
        assert cfg.retrieval == RetrievalConfig()
        assert cfg.graph == GraphConfig()

    def test_parse_none_is_all_defaults(self):
        cfg = SourceConfig.parse(None)
        assert cfg == SourceConfig()

    def test_chunking_defaults_match_worker(self):
        # Byte-identical-ingest guarantee: the defaults keep the worker's long-standing chunk sizes.
        c = ChunkingConfig()
        assert c.strategy == "classic_chunk"
        assert c.max_tokens == 1250
        assert c.min_tokens == 150
        assert c.chunk_overlap == 0
        assert c.duplicate_headers is False

    def test_chunk_overlap_validation(self):
        """Ensure chunk_overlap permits non-negative values and rejects negative values."""
        assert ChunkingConfig(chunk_overlap=50).chunk_overlap == 50
        with pytest.raises(ValidationError, match="chunk_overlap must be >= 0"):
            ChunkingConfig(chunk_overlap=-1)

    def test_retrieval_defaults(self):
        r = RetrievalConfig()
        assert r.retriever == "classic"
        assert r.exposure == "prefetch"
        assert r.chunks == 6
        assert r.score_threshold is None
        assert r.rephrase_query is True
        assert r.show_links is True
        assert r.reranker is None
        assert r.prescreen is None

    def test_show_links_can_be_turned_off(self):
        cfg = SourceConfig.model_validate({"retrieval": {"show_links": False}})
        assert cfg.retrieval.show_links is False

    def test_parse_partial_merges_onto_defaults(self):
        cfg = SourceConfig.parse({"retrieval": {"chunks": 5}})
        assert cfg.retrieval.chunks == 5
        # Untouched fields keep their defaults.
        assert cfg.retrieval.retriever == "classic"
        assert cfg.chunking.max_tokens == 1250

    def test_parse_clamps_legacy_chunk_size_without_discarding_config(self):
        cfg = SourceConfig.parse(
            {
                "kind": "wiki",
                "chunking": {"strategy": "recursive", "max_tokens": 100_000},
                "retrieval": {"chunks": 5},
            }
        )

        assert cfg.kind == "wiki"
        assert cfg.chunking.strategy == "recursive"
        assert cfg.chunking.max_tokens == 4096
        assert cfg.retrieval.chunks == 5

    def test_parse_bad_type_falls_back_to_defaults(self):
        # Lenient read: a non-dict / invalid blob never crashes the caller.
        assert SourceConfig.parse("not-a-dict") == SourceConfig()
        assert SourceConfig.parse({"retrieval": {"chunks": "lots"}}) == SourceConfig()
        assert SourceConfig.parse({"unknown_key": 1}) == SourceConfig()


@pytest.mark.unit
class TestStrictWrite:
    def test_model_validate_rejects_bad_type(self):
        with pytest.raises(ValidationError):
            SourceConfig.model_validate({"retrieval": {"chunks": "lots"}})

    def test_model_validate_rejects_unknown_key(self):
        with pytest.raises(ValidationError):
            SourceConfig.model_validate({"unexpected": True})

    def test_chunks_upper_bound_rejected(self):
        with pytest.raises(ValidationError):
            RetrievalConfig(chunks=501)

    def test_chunks_lower_bound_rejected(self):
        with pytest.raises(ValidationError):
            RetrievalConfig(chunks=0)

    def test_chunks_accepts_small_and_ceiling_values(self):
        assert RetrievalConfig(chunks=2).chunks == 2
        assert RetrievalConfig(chunks=500).chunks == 500

    def test_chunk_max_tokens_rejects_values_above_ceiling(self):
        with pytest.raises(ValidationError, match="must be <= 4096"):
            ChunkingConfig(max_tokens=100_000)

    def test_chunk_max_tokens_rejects_values_below_one(self):
        with pytest.raises(ValidationError, match="must be >= 1"):
            ChunkingConfig(max_tokens=0)

    def test_chunk_max_tokens_accepts_ceiling(self):
        assert ChunkingConfig(max_tokens=4096).max_tokens == 4096

    def test_model_validate_accepts_full_valid_config(self):
        cfg = SourceConfig.model_validate(
            {
                "kind": "classic",
                "chunking": {
                    "strategy": "classic_chunk",
                    "max_tokens": 800,
                    "min_tokens": 100,
                    "duplicate_headers": True,
                },
                "retrieval": {
                    "retriever": "classic",
                    "exposure": "prefetch",
                    "chunks": 4,
                    "score_threshold": 0.2,
                    "rephrase_query": False,
                },
            }
        )
        assert cfg.chunking.max_tokens == 800
        assert cfg.retrieval.score_threshold == 0.2
        assert cfg.retrieval.rephrase_query is False


@pytest.mark.unit
class TestRephraseWith:
    def test_the_default_is_the_model_and_is_not_written(self):
        """A worker from before the key would read a config that names it as an empty one."""
        assert RetrievalConfig().rephrase_with == "model"
        for config in (SourceConfig(), SourceConfig.model_validate({"retrieval": {"rephrase_with": "model"}})):
            assert "rephrase_with" not in config.model_dump()["retrieval"]
            assert "rephrase_with" not in config.model_dump(mode="json")["retrieval"]

    def test_the_other_choice_round_trips(self):
        config = SourceConfig.model_validate({"retrieval": {"rephrase_with": "previous_question", "chunks": 4}})
        dumped = config.model_dump(mode="json")
        assert dumped["retrieval"]["rephrase_with"] == "previous_question" and dumped["retrieval"]["chunks"] == 4
        assert SourceConfig.model_validate(dumped) == config

    def test_an_unknown_choice_is_refused(self):
        with pytest.raises(ValidationError):
            RetrievalConfig(rephrase_with="guess")


@pytest.mark.unit
class TestPreScreenConfig:
    def test_defaults(self):
        ps = PreScreenConfig()
        assert ps.candidate_k == 40
        assert ps.model is None
        assert ps.batch_size == 10
        assert ps.max_keep == 8

    def test_max_keep_must_not_exceed_candidate_k(self):
        with pytest.raises(ValidationError):
            PreScreenConfig(candidate_k=5, max_keep=10)

    def test_bounds_rejected(self):
        with pytest.raises(ValidationError):
            PreScreenConfig(candidate_k=0)
        with pytest.raises(ValidationError):
            PreScreenConfig(batch_size=1000)

    def test_prescreen_default_off(self):
        assert RetrievalConfig().prescreen is None
        assert RetrievalConfig().prescreen_config() is None

    def test_retrieval_validates_prescreen_dict_strictly(self):
        # candidate_k < chunks is rejected on the write path.
        with pytest.raises(ValidationError):
            RetrievalConfig.model_validate(
                {"chunks": 20, "prescreen": {"candidate_k": 5}}
            )

    def test_retrieval_normalises_prescreen(self):
        rc = RetrievalConfig.model_validate(
            {"chunks": 2, "prescreen": {"candidate_k": 30, "max_keep": 4}}
        )
        ps = rc.prescreen_config()
        assert ps.candidate_k == 30
        assert ps.max_keep == 4
        # Defaults filled in.
        assert ps.batch_size == 10

    def test_prescreen_config_lenient_read(self):
        # A garbage stored prescreen blob never crashes the read path.
        rc = RetrievalConfig.model_construct(prescreen={"candidate_k": "x"})
        assert rc.prescreen_config() is None


@pytest.mark.unit
class TestPrescreenIsLlmOnly:
    def test_a_stored_llm_backend_still_validates(self):
        ps = PreScreenConfig.model_validate({"backend": "llm", "candidate_k": 40, "max_keep": 8})
        assert ps.model_dump() == {"candidate_k": 40, "model": None, "batch_size": 10, "max_keep": 8}
        cfg = SourceConfig.parse({"retrieval": {"prescreen": {"backend": "llm", "candidate_k": 40}}})
        assert cfg.retrieval.prescreen == {"candidate_k": 40, "model": None, "batch_size": 10, "max_keep": 8}
        assert RetrievalConfig(prescreen={"backend": "llm"}).prescreen_config().candidate_k == 40

    @pytest.mark.parametrize("bad", [{"backend": "decision"}, {"min_relevance": 0.3}])
    def test_the_decision_fields_are_gone(self, bad):
        with pytest.raises(ValidationError):
            PreScreenConfig(**bad)


@pytest.mark.unit
class TestRerankerConfig:
    def test_defaults(self):
        r = RerankerConfig()
        assert (r.type, r.min_relevance, r.candidate_k) == ("decision", None, None)
        assert (r.threshold, r.pool) == (0.0, DEFAULT_CANDIDATE_K) and DEFAULT_CANDIDATE_K == 20

    def test_fills_the_slot(self):
        r = RetrievalConfig(reranker={"type": "decision", "min_relevance": 0.1, "candidate_k": 30})
        assert r.reranker == {"type": "decision", "min_relevance": 0.1, "candidate_k": 30}
        assert r.reranker_config() == RerankerConfig(min_relevance=0.1, candidate_k=30)
        assert (r.reranker_config().threshold, r.reranker_config().pool) == (0.1, 30)

    def test_null_is_off(self):
        assert RetrievalConfig().reranker is None and RetrievalConfig().reranker_config() is None
        assert RetrievalConfig(reranker=None).reranker_config() is None

    @pytest.mark.parametrize(
        "bad",
        [{"type": "off"}, {"type": "cohere"}, {"min_relevance": 2}, {"candidate_k": 0}, {"candidate_k": 101},
         {"model": "x"}],
    )
    def test_strict_on_write(self, bad):
        with pytest.raises(ValidationError):
            RetrievalConfig(reranker=bad)

    def test_lenient_on_read(self):
        # The slot was reserved and took any dict; such a row is off and keeps the rest of its config.
        cfg = SourceConfig.parse({"retrieval": {"chunks": 4, "reranker": {"kind": "cross-encoder"}}})
        assert cfg.retrieval.chunks == 4 and cfg.retrieval.reranker is None
        cfg = SourceConfig.parse({"retrieval": {"chunks": 4, "reranker": {"type": "off"}}})
        assert cfg.retrieval.chunks == 4 and cfg.retrieval.reranker is None

    def test_accessor_is_lenient(self):
        r = RetrievalConfig.model_construct(reranker={"type": "bogus"})
        assert r.reranker_config() is None


@pytest.mark.unit
class TestRelevanceOrPrescreen:
    def test_both_set_is_refused_with_a_message_a_user_can_act_on(self):
        with pytest.raises(ValidationError) as caught:
            RetrievalConfig(reranker={"min_relevance": 0.3}, prescreen={"candidate_k": 40})
        assert RELEVANCE_OR_PRESCREEN in str(caught.value)
        assert validation_message(caught.value, "static") == RELEVANCE_OR_PRESCREEN

    def test_other_failures_keep_the_static_message(self):
        with pytest.raises(ValidationError) as caught:
            RetrievalConfig(reranker={"min_relevance": 2})
        assert validation_message(caught.value, "static") == "static"

    def test_either_alone_is_fine(self):
        assert RetrievalConfig(reranker={}).reranker_config() is not None
        assert RetrievalConfig(prescreen={}).prescreen_config() is not None

    def test_a_stored_row_with_both_keeps_its_prescreen(self):
        cfg = SourceConfig.parse(
            {"chunking": {"max_tokens": 900}, "retrieval": {"reranker": {}, "prescreen": {"candidate_k": 40}}}
        )
        assert cfg.chunking.max_tokens == 900
        assert cfg.retrieval.reranker is None and cfg.retrieval.prescreen_config().candidate_k == 40


@pytest.mark.unit
class TestRetrieverName:
    """A source names a registered retriever; a blank name is no name."""

    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_a_blank_name_is_the_default(self, blank):
        assert RetrievalConfig.model_validate({"retriever": blank}).retriever == "classic"

    def test_a_name_is_stripped(self):
        assert RetrievalConfig.model_validate({"retriever": " hybrid "}).retriever == "hybrid"

    def test_an_unknown_name_is_refused_on_write_with_a_message_a_user_can_act_on(self):
        with pytest.raises(ValidationError) as caught:
            SourceConfig.model_validate({"retrieval": {"retriever": "bogus"}})
        assert validation_message(caught.value, "static") == "Unknown retriever 'bogus'."

    def test_every_registered_name_is_accepted(self):
        from docsgpt.retriever.retriever_creator import RetrieverCreator

        for name in RetrieverCreator.retrievers:
            assert RetrievalConfig(retriever=name).retriever == name

    def test_a_name_in_any_case_is_accepted_and_lowercased_as_the_dispatcher_reads_it(self):
        assert RetrievalConfig.model_validate({"retriever": " Hybrid "}).retriever == "hybrid"

    def test_a_stored_row_with_a_mixed_case_name_keeps_its_retriever(self):
        cfg = SourceConfig.parse({"retrieval": {"retriever": "GraphRAG", "chunks": 9}})
        assert cfg.retrieval.retriever == "graphrag"
        assert cfg.retrieval.chunks == 9

    def test_an_unknown_name_in_another_case_is_still_refused(self):
        with pytest.raises(ValidationError):
            RetrievalConfig.model_validate({"retriever": "Bogus"})

    def test_a_stored_row_with_an_unknown_name_reads_as_classic_and_keeps_the_rest(self):
        cfg = SourceConfig.parse({"chunking": {"max_tokens": 900}, "retrieval": {"retriever": "bogus", "chunks": 9}})
        assert (cfg.retrieval.retriever, cfg.retrieval.chunks, cfg.chunking.max_tokens) == ("classic", 9, 900)


@pytest.mark.unit
class TestGraphConfig:
    def test_defaults(self):
        g = GraphConfig()
        assert g.extraction_model is None
        assert g.max_chunks is None
        assert not hasattr(g, "gleanings")

    def test_parse_graph_block_round_trips(self):
        raw = {
            "kind": "graphrag",
            "graph": {
                "extraction_model": "gpt-4o-mini",
                "max_chunks": 500,
            },
        }
        cfg = SourceConfig.parse(raw)
        assert cfg.kind == "graphrag"
        assert cfg.graph.extraction_model == "gpt-4o-mini"
        assert cfg.graph.max_chunks == 500
        dumped = cfg.model_dump()
        assert SourceConfig.model_validate(dumped) == cfg
        assert dumped["graph"] == {
            "extraction_model": "gpt-4o-mini",
            "max_chunks": 500,
        }

    def test_a_saved_gleanings_key_still_loads_and_is_dropped(self):
        # ``gleanings`` was in the schema and never used (D35). A stored config
        # or an older client still carrying it keeps every other setting.
        raw = {"kind": "graphrag", "graph": {"extraction_model": "m", "max_chunks": 9, "gleanings": 1}}

        for cfg in (SourceConfig.parse(raw), SourceConfig.model_validate(raw)):
            assert cfg.kind == "graphrag"
            assert cfg.graph.extraction_model == "m" and cfg.graph.max_chunks == 9
            assert "gleanings" not in cfg.model_dump()["graph"]

    def test_forbid_unknown_graph_key(self):
        with pytest.raises(ValidationError):
            SourceConfig.model_validate({"graph": {"unknown": 1}})
        with pytest.raises(ValidationError):
            GraphConfig(unknown=1)

    def test_negative_values_rejected(self):
        with pytest.raises(ValidationError):
            GraphConfig(max_chunks=0)

    def test_parse_lenient_on_garbage_graph(self):
        # A non-dict / invalid graph blob falls back to all-defaults on read.
        assert SourceConfig.parse({"graph": "nope"}) == SourceConfig()
        assert SourceConfig.parse({"graph": {"max_chunks": "lots"}}) == SourceConfig()
        # Missing graph block still yields the default GraphConfig.
        cfg = SourceConfig.parse({"kind": "graphrag"})
        assert cfg.graph == GraphConfig()

    def test_graph_enabled_sets_kind_and_retriever(self):
        out = SourceConfig().graph_enabled()
        assert out["kind"] == "graphrag"
        assert out["retrieval"]["retriever"] == "graphrag"
        # Round-trips through strict validation.
        assert SourceConfig.model_validate(out).kind == "graphrag"

    def test_graph_enabled_preserves_other_fields(self):
        cfg = SourceConfig.parse(
            {"retrieval": {"chunks": 7, "exposure": "agentic_tool"}}
        )
        out = cfg.graph_enabled()
        assert out["retrieval"]["chunks"] == 7
        assert out["retrieval"]["exposure"] == "agentic_tool"
        assert out["retrieval"]["retriever"] == "graphrag"


class TestParsingConfig:
    """``parsing.ocr``: whether a source's scanned pages and images are read (``auto``) or left out (``off``)."""

    def test_ocr_follows_the_deployment_by_default(self):
        assert SourceConfig().parsing.ocr == "auto"
        assert SourceConfig.parse({}).parsing.ocr == "auto"

    def test_the_default_is_left_out_of_what_is_stored_and_sent(self):
        """A worker from before the setting refuses a config with a section it does not know, and reads defaults.

        So a config says ``parsing`` only when it turns OCR off: every other
        source's stored config, and the config its ingest task carries, stay
        readable by the workers of the release before.
        """
        assert "parsing" not in SourceConfig().model_dump()
        assert "parsing" not in SourceConfig.model_validate({"parsing": {"ocr": "auto"}}).model_dump()
        assert "parsing" not in SourceConfig().model_dump(mode="json")
        assert "parsing" not in SourceConfig().wiki_enabled() and "parsing" not in SourceConfig().graph_enabled()
        assert set(SourceConfig().model_dump()) == {"kind", "chunking", "retrieval", "graph"}
        assert SourceConfig.model_validate({"parsing": {"ocr": "off"}}).model_dump()["parsing"] == {"ocr": "off"}

    def test_off_round_trips(self):
        config = SourceConfig.model_validate({"parsing": {"ocr": "off"}})
        assert config.parsing.ocr == "off"
        assert SourceConfig.parse(config.model_dump()).parsing.ocr == "off"

    @pytest.mark.parametrize("bad", [{"ocr": "on"}, {"ocr": "OFF"}, {"ocr": True}, {"ocr": None}, {"engine": "x"}])
    def test_unknown_values_are_refused_on_write(self, bad):
        with pytest.raises(ValidationError):
            SourceConfig.model_validate({"parsing": bad})

    def test_a_row_it_cannot_read_reads_as_the_defaults(self):
        assert SourceConfig.parse({"parsing": {"ocr": "sometimes"}}).parsing.ocr == "auto"

    def test_a_row_from_before_the_setting_keeps_its_other_sections(self):
        config = SourceConfig.parse({"chunking": {"max_tokens": 800}})
        assert config.chunking.max_tokens == 800 and config.parsing.ocr == "auto"

    def test_the_wiki_and_graph_flips_keep_it(self):
        config = SourceConfig.model_validate({"parsing": {"ocr": "off"}})
        assert config.wiki_enabled()["parsing"] == {"ocr": "off"}
        assert config.graph_enabled()["parsing"] == {"ocr": "off"}
