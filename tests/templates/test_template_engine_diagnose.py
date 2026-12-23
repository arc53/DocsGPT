"""Diagnosing a failed render from the template source, never from the error's message."""

import dataclasses
from typing import Any, Dict

import pytest
from jinja2.exceptions import SecurityError

from docsgpt.templates import template_engine
from docsgpt.templates.template_engine import (
    RenderDiagnosis,
    TemplateEngine,
    TemplateLimitError,
    TemplateRenderError,
)

SECRET = "private-caller-text"


@pytest.fixture
def engine() -> TemplateEngine:
    return TemplateEngine()


@pytest.fixture
def context() -> Dict[str, Any]:
    return {"agent": {"query": SECRET, "name": "Support"}, "items": [1, 2]}


def _diagnose(engine: TemplateEngine, source: str, context: Dict[str, Any]) -> RenderDiagnosis:
    with pytest.raises(TemplateRenderError) as info:
        engine.render(source, context)
    return engine.diagnose(info.value, source, context)


def _assert_no_secret(diagnosis: RenderDiagnosis) -> None:
    for value in dataclasses.astuple(diagnosis):
        assert SECRET not in str(value)
    assert SECRET not in repr(diagnosis)


@pytest.mark.unit
class TestSyntax:
    def test_line_and_source_only_message(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        diagnosis = _diagnose(engine, "Hello\n\n{% for i in %}{% endfor %}", context)
        assert diagnosis.category == "syntax"
        assert diagnosis.line == 3
        assert diagnosis.name is None
        assert diagnosis.message == "Expected an expression, got 'end of statement block'"

    def test_accepts_the_jinja_error_itself(self, engine: TemplateEngine) -> None:
        source = "a\n{{ 1 + }}"
        with pytest.raises(TemplateRenderError) as info:
            engine.render(source, {})
        diagnosis = engine.diagnose(info.value.__cause__, source)
        assert (diagnosis.category, diagnosis.line) == ("syntax", 2)

    @pytest.mark.parametrize(
        "source, expected",
        [
            ("a\n{{ 1 + }}", RenderDiagnosis(category="syntax", line=2, message=None)),
            (
                "Summary\n{{ agent.name | summarise }}",
                RenderDiagnosis(category="unknown_filter", line=2, name="summarise"),
            ),
        ],
    )
    def test_message_only_from_compiling_the_source_again(
        self, engine: TemplateEngine, monkeypatch: pytest.MonkeyPatch, source: str, expected: RenderDiagnosis
    ) -> None:
        """A failed recompile leaves the source line and any parsed filter name available."""
        with pytest.raises(TemplateRenderError) as info:
            engine.render(source, {})

        def broken(_source: str) -> None:
            raise RuntimeError(SECRET)

        monkeypatch.setattr(engine._env, "from_string", broken)
        diagnosis = engine.diagnose(info.value, source)
        assert diagnosis == expected


@pytest.mark.unit
class TestUnknownFilterAndTest:
    def test_compile_time_filter_is_named(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        diagnosis = _diagnose(engine, "Summary:\n\n{{ agent.name | summarise }}", context)
        assert diagnosis == RenderDiagnosis(category="unknown_filter", line=3, name="summarise")

    def test_two_unknown_filters_stay_unnamed(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        diagnosis = _diagnose(engine, "{{ agent.name | foo | bar }}", context)
        assert diagnosis == RenderDiagnosis(category="unknown_filter", line=1, name=None)

    def test_runtime_filter_in_a_taken_block_is_named(
        self, engine: TemplateEngine, context: Dict[str, Any]
    ) -> None:
        source = "x\n{% if agent %}\n{{ agent.name | summarise }}\n{% endif %}"
        diagnosis = _diagnose(engine, source, context)
        assert diagnosis == RenderDiagnosis(category="unknown_filter", line=3, name="summarise")

    def test_runtime_test_is_named(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        diagnosis = _diagnose(engine, "x\n{% if agent is fooish %}y{% endif %}", context)
        assert diagnosis == RenderDiagnosis(category="unknown_test", line=2, name="fooish")

    def test_a_filter_named_by_a_run_value_stays_unnamed(
        self, engine: TemplateEngine, context: Dict[str, Any]
    ) -> None:
        diagnosis = _diagnose(engine, "x\n{{ items | map(agent.query) | list }}", context)
        assert diagnosis.name is None
        assert diagnosis.line == 2
        assert diagnosis.category == "other"
        assert diagnosis.error_type == "TemplateRuntimeError"
        _assert_no_secret(diagnosis)


@pytest.mark.unit
class TestUndefined:
    def test_static_missing_variable_on_its_own_line_is_named(
        self, engine: TemplateEngine, context: Dict[str, Any]
    ) -> None:
        diagnosis = _diagnose(engine, "Hello {{ agent.name }}\n\n{{ summary() }}", context)
        assert diagnosis == RenderDiagnosis(category="undefined", line=3, name="summary")

    def test_static_missing_key_is_named_by_its_path(
        self, engine: TemplateEngine, context: Dict[str, Any]
    ) -> None:
        diagnosis = _diagnose(engine, "x\n{{ agent.missing | int }} for {{ agent.name }}", context)
        assert diagnosis == RenderDiagnosis(category="undefined", line=2, name="agent.missing")

    def test_without_the_context_nothing_is_named(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        source = "x\n{{ summary() }}"
        with pytest.raises(TemplateRenderError) as info:
            engine.render(source, context)
        assert engine.diagnose(info.value, source) == RenderDiagnosis(category="undefined", line=2, name=None)

    def test_two_missing_references_stay_unnamed(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        diagnosis = _diagnose(engine, "{{ first }}{{ second() }}", context)
        assert diagnosis == RenderDiagnosis(category="undefined", line=1, name=None)

    @pytest.mark.parametrize(
        "source, line",
        [
            ("a\n{{ agent[agent.query]() }}", 2),
            ("a\nb\n{{ agent[agent.query] | int }}", 3),
            ("x\n{{ (agent | attr(agent.query))() }}", 2),
            ("x\n{{ (items | map(attribute=agent.query) | first)() }}", 2),
        ],
    )
    def test_dynamic_lookup_stays_unnamed(
        self, engine: TemplateEngine, context: Dict[str, Any], source: str, line: int
    ) -> None:
        diagnosis = _diagnose(engine, source, context)
        assert diagnosis == RenderDiagnosis(category="undefined", line=line, name=None)
        _assert_no_secret(diagnosis)

    def test_a_dynamic_value_set_on_another_line_stays_unnamed(
        self, engine: TemplateEngine, context: Dict[str, Any]
    ) -> None:
        source = "x\n{% set x = agent[agent.query] %}\n{{ x.foo() }}"
        diagnosis = _diagnose(engine, source, context)
        assert diagnosis == RenderDiagnosis(category="undefined", line=3, name=None)
        _assert_no_secret(diagnosis)

    @pytest.mark.parametrize(
        "source, name",
        [
            ('{{ agent["missing"]() }}', "agent.missing"),
            ("{{ rows[0].foo() }}", "rows[0].foo"),
            ('{{ rows[0]["no such"]() }}', "rows[0]['no such']"),
            ("{{ agent.name.upper() }} {{ summary() }}", "summary"),
            ("{{ range(2) | list }}{{ summary() }}", "summary"),
            (
                '{% if false %}{% import "m" as m %}{% from "m" import a, b as c %}{% endif %}{{ summary() }}',
                "summary",
            ),
        ],
    )
    def test_static_references_are_resolved(
        self, engine: TemplateEngine, context: Dict[str, Any], source: str, name: str
    ) -> None:
        context["rows"] = [{"a": 1}]
        assert _diagnose(engine, source, context).name == name

    @pytest.mark.parametrize(
        "source, name",
        [
            ("{{ agent.items.foo.bar() }}", None),
            ("{{ agent['items'].foo.bar() }}", "agent['items'].foo.bar"),
            ("{{ agent['values'].foo.bar() }}", None),
            ("{{ agent.items() }}{{ summary() }}", "summary"),
            ("{{ agent.name[0] }}{{ summary() }}", "summary"),
            ("{{ agent.mro.foo.bar() }}", "agent.mro.foo.bar"),
            ("{{ agent.name.mro() }}", "agent.name.mro"),
            ("{{ rows[0].get.foo() }}", None),
            ("{{ rows[0]['get'].foo() }}", "rows[0]['get'].foo"),
        ],
    )
    def test_attributes_and_literal_items_follow_jinja_lookup_order(
        self, engine: TemplateEngine, context: Dict[str, Any], source: str, name: str | None
    ) -> None:
        """A dotted method takes precedence, while brackets address the dictionary entry first."""
        context["agent"]["items"] = {"foo": {}}
        context["agent"]["mro"] = {"foo": {}}
        context["rows"] = [{"get": {}}]
        assert _diagnose(engine, source, context) == RenderDiagnosis(category="undefined", line=1, name=name)

    @pytest.mark.parametrize(
        "source",
        [
            "{{ agent._private }}{{ summary() }}",
            "{{ thing.size }}{{ summary() }}",
            "{{ agent.get('name').foo() }}",
            "{{ summary(items | sort(*[])) }}",
            "x\n{{ agent[\nagent.query].foo() }}",
            "x\n{{ agent[agent.query]\n.foo() }}",
        ],
    )
    def test_uncertain_references_stay_unnamed(
        self, engine: TemplateEngine, context: Dict[str, Any], source: str
    ) -> None:
        context["thing"] = object()
        diagnosis = _diagnose(engine, source, context)
        assert diagnosis.category == "undefined"
        assert diagnosis.name is None
        _assert_no_secret(diagnosis)

    def test_a_macro_argument_stays_unnamed(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        source = "x\n{% macro m(a) %}\n{{ a.b() }}\n{% endmacro %}\n{{ m(agent) }}"
        diagnosis = _diagnose(engine, source, context)
        assert diagnosis == RenderDiagnosis(category="undefined", line=3, name=None)

    @pytest.mark.parametrize(
        "expression, name",
        [("greet.missing()", None), ("summary()", "summary")],
    )
    def test_a_macro_is_local_to_the_template(
        self, engine: TemplateEngine, context: Dict[str, Any], expression: str, name: str | None
    ) -> None:
        """A macro is already defined, but unrelated context variables can still be missing."""
        source = "{% macro greet() %}Hello{% endmacro %}\n{{ " + expression + " }}"
        assert _diagnose(engine, source, context) == RenderDiagnosis(category="undefined", line=2, name=name)


@pytest.mark.unit
class TestSecurity:
    def test_refused_access_gives_the_line_only(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        context["agent"]["query"] = "__class__"
        diagnosis = _diagnose(engine, "x\n{{ (agent.name | attr(agent.query))() }}", context)
        assert diagnosis == RenderDiagnosis(category="security", line=2)

    @pytest.mark.parametrize(
        "source, reason",
        [
            ("x\n{{ 'a' * 10000000 }}", "size"),
            ("x\n{{ 10 ** 200000 }}", "integer"),
            ("x\n{% for i in range(100000) %}{% for j in range(100000) %}{% endfor %}{% endfor %}", "steps"),
        ],
    )
    def test_engine_limit_gives_a_fixed_reason(
        self, engine: TemplateEngine, context: Dict[str, Any], source: str, reason: str
    ) -> None:
        diagnosis = _diagnose(engine, source, context)
        assert diagnosis == RenderDiagnosis(category="limit", line=2, reason=reason)

    def test_output_limit_reason(
        self, engine: TemplateEngine, context: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(template_engine, "MAX_TEMPLATE_OUTPUT", 100)
        diagnosis = _diagnose(engine, "x\n{% for i in range(100) %}{{ 'abcdef' }}{% endfor %}", context)
        assert (diagnosis.category, diagnosis.reason) == ("limit", "output")

    def test_limit_error_is_still_a_security_error_with_its_message(self, engine: TemplateEngine) -> None:
        with pytest.raises(TemplateRenderError, match="repeated sequence too long") as info:
            engine.render("{{ 'a' * 10000000 }}", {})
        cause = info.value.__cause__
        assert isinstance(cause, TemplateLimitError)
        assert isinstance(cause, SecurityError)
        assert cause.reason == "size"


@pytest.mark.unit
class TestOther:
    def test_names_only_the_type(self, engine: TemplateEngine, context: Dict[str, Any]) -> None:
        context["items"] = [SECRET]
        diagnosis = _diagnose(engine, "x\n\n{{ items.index(agent.name) }}", context)
        assert diagnosis == RenderDiagnosis(category="other", line=3, error_type="ValueError")
        _assert_no_secret(diagnosis)

    def test_a_wrapper_without_a_cause(self, engine: TemplateEngine) -> None:
        diagnosis = engine.diagnose(TemplateRenderError(SECRET), "{{ x }}")
        assert diagnosis == RenderDiagnosis(category="other", line=None, error_type="TemplateRenderError")
        _assert_no_secret(diagnosis)
