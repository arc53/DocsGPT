"""The prompt recipe: improving a prompt with checked edits, writing a new one after questions, and starters."""

from __future__ import annotations

import json

import pytest

from docsgpt.drafter.catalog import Workspace
from docsgpt.drafter.output import echo_length, EVENT_CHARS
from docsgpt.drafter.prompt_edits import apply_edits, CONTENT_MAX, MAX_EDITS
from docsgpt.drafter.prompt_recipe import (
    context_data,
    instructions,
    parse_context,
    PROMPT_RECIPE,
    READ_MAX,
    validate,
)
from docsgpt.drafter.prompt_rules import TEMPLATE_PROBLEM
from docsgpt.drafter.recipe import BadDraftRequest, DraftRequest, get_recipe, ProposalInvalid
from docsgpt.drafter.runner import run_draft
from docsgpt.drafter.service import parse_messages
from docsgpt.prompts.composer import compose_preset
from tests.drafter.fakes import calls, FakeLLM, MODEL, tool_call

PERSONA = (
    "You answer customer questions for Meridian Freight Group.\n"
    "Use the context below to answer. Today is a good day.\n"
    "Be polite and concise."
)


def _req(mode="improve", content=PERSONA, *user_messages, name="Support reply", **extra) -> DraftRequest:
    messages = [{"role": "user", "content": m} for m in (user_messages or ("Stop it from making up prices",))]
    context = parse_context({"mode": mode, "prompt": {"id": "p1", "name": name, "content": content}, **extra})
    return DraftRequest("alice", "prompt", messages, context, "drafter:t")


def _improve(edits, content=PERSONA, messages=(), **extra):
    args = {"message": "Done.", "edits": edits, **extra}
    return validate(args, _req("improve", content, *messages), Workspace())


def _edit(find, replace, reason="Because."):
    return {"find": find, "replace": replace, "reason": reason}


def _applied(proposal, content=PERSONA):
    """The text with a proposal's edits applied, as the review applies them."""
    return apply_edits(content, proposal["edits"])[1]


@pytest.mark.unit
class TestContext:
    def test_values_are_cleaned(self):
        ctx = parse_context({
            "mode": "improve",
            "prompt": {"id": " p1 ", "name": "Sup\x00port", "content": "Hi\r\nthere"},
        })
        assert ctx == {"mode": "improve", "prompt": {"id": "p1", "name": "Support", "content": "Hi\nthere"},
                       "starter": None, "skip_questions": False}

    def test_a_starter_is_read_for_write_only_and_skip_for_write_and_improve(self):
        write = parse_context({"mode": "write", "prompt": {"content": ""}, "starter": "website",
                               "skip_questions": True})
        assert (write["starter"], write["skip_questions"]) == ("website", True)
        assert parse_context({"mode": "write", "prompt": {}, "starter": "space-station"})["starter"] is None
        improve = parse_context({"mode": "improve", "prompt": {"content": "x"}, "starter": "website",
                                 "skip_questions": True})
        assert (improve["starter"], improve["skip_questions"]) == (None, True)

    @pytest.mark.parametrize("starter", [["website"], {"website": 1}, 5])
    def test_a_starter_that_is_not_a_string_is_dropped(self, starter):
        assert parse_context({"mode": "write", "prompt": {}, "starter": starter})["starter"] is None

    @pytest.mark.parametrize("raw", [
        {"mode": "rewrite", "prompt": {"content": "x"}},
        {"mode": "improve", "prompt": {"content": "   "}},
        {"mode": "improve"},
        {"mode": "write", "prompt": ["x"]},
    ])
    def test_unusable_contexts_are_refused(self, raw):
        with pytest.raises(BadDraftRequest):
            parse_context(raw)

    def test_a_prompt_over_the_drafting_cap_is_read_whole(self):
        # The prompt routes save any length: edits must fit the whole saved text, not a cut copy.
        long = "Be brief.\n" + "x" * CONTENT_MAX + "\nThe end."
        ctx = parse_context({"mode": "improve", "prompt": {"content": long}})
        assert ctx["prompt"]["content"] == long
        assert context_data(DraftRequest("alice", "prompt", [], ctx, "t"), Workspace())["prompt"]["content"] == long

    def test_a_prompt_up_to_the_read_cap_is_read_and_a_longer_one_refused(self):
        assert len(parse_context({"mode": "improve", "prompt": {"content": "x" * READ_MAX}})["prompt"]["content"]) \
            == READ_MAX
        with pytest.raises(BadDraftRequest, match=f"{READ_MAX:,}"):
            parse_context({"mode": "improve", "prompt": {"content": "x" * (READ_MAX + 1)}})

    def test_the_read_cap_counts_the_text_as_cleaned(self):
        # Invisible characters the model never reads don't count.
        ctx = parse_context({"mode": "improve", "prompt": {"content": "x" * READ_MAX + "\u200b" * 10}})
        assert ctx["prompt"]["content"] == "x" * READ_MAX

    def test_the_model_reads_the_prompt_and_its_mode(self):
        data = context_data(_req(), Workspace())
        assert data == {"mode": "improve", "prompt": {"name": "Support reply", "content": PERSONA, "kind": "persona"}}
        assert context_data(_req(content="Hi {{ system.date }}"), Workspace())["prompt"]["kind"] == "template"


@pytest.mark.unit
class TestInstructions:
    def test_key_rules_are_stated(self):
        text = instructions(_req(), Workspace())
        for rule in (
            "exactly once", "must not overlap", "'' deletes", "anchor",
            "plain text with no {{ }} variables", "today's date",
            "Never add {{ tools... }} variables unless the user asks",
            "keep its sections and {% if %} blocks", "{{ source.citation_rules }}",
            "change only what the user asked for", "{{ passthrough.",
        ):
            assert rule in text, rule

    def test_the_local_date_and_time_variables_are_named(self):
        text = instructions(_req(), Workspace())
        for variable in ("{{ system.local_date }}", "{{ system.local_time }}", "{{ system.timezone }}"):
            assert variable in text, variable
        assert "{{ system.date }} and {{ system.time }} are UTC" in text
        # An API call can name the zone too, so UTC is only the fallback.
        assert "a schedule's, the browser's in a web-app chat, or the one an API call names; UTC otherwise" in text

    def test_write_mode_asks_for_a_persona(self):
        text = instructions(_req("write", ""), Workspace())
        assert "Write a new prompt" in text and "name" in text
        assert "exactly once" not in text

    def test_improve_asks_only_for_a_detail_only_the_user_knows(self):
        assert PROMPT_RECIPE.asks(_req()) is True
        assert PROMPT_RECIPE.asks(_req(skip_questions=True)) is False
        text = instructions(_req(), Workspace())
        for rule in ("a detail only the user knows", "call ask_user once", "a typed question",
                     "Ask about nothing else", "Never leave placeholders"):
            assert rule in text, rule

    @pytest.mark.parametrize("mode,content", [("improve", PERSONA), ("write", ""), ("review", PERSONA)])
    def test_the_legacy_summaries_marker_is_named_as_filled(self, mode, content):
        text = instructions(_req(mode, content), Workspace())
        for rule in ("{summaries} (single braces)", "DocsGPT fills it with the retrieved documents",
                     "not a placeholder", "keep it where it is"):
            assert rule in text, rule

    def test_the_website_brief_leaves_the_language_line_to_docsgpt(self):
        text = instructions(_req("write", "", starter="website"), Workspace())
        assert "It answers in the visitor's language" not in text
        assert "DocsGPT already answers in the visitor's language: don't add a line for it" in text

    def test_write_asks_first_unless_skipped(self):
        assert PROMPT_RECIPE.asks(_req("write", "")) is True
        assert PROMPT_RECIPE.asks(_req("write", "", skip_questions=True)) is False
        text = instructions(_req("write", ""), Workspace())
        for rule in ("company or product", "where it sends people", "no options", "placeholder",
                     "Never leave placeholders", "assumptions", "suggestions"):
            assert rule in text, rule

    @pytest.mark.parametrize("starter,marker", [
        ("website", "public website"), ("helpdesk", "staff"), ("research", "documents disagree"),
    ])
    def test_a_starter_brings_its_brief(self, starter, marker):
        assert marker in instructions(_req("write", "", starter=starter), Workspace())
        assert marker not in instructions(_req("write", ""), Workspace())

    def test_improve_suggests_next_changes(self):
        assert "suggestions" in instructions(_req(), Workspace())

    @pytest.mark.parametrize("mode,content", [("write", ""), ("improve", PERSONA)])
    def test_follow_ups_stay_on_the_prompts_text(self, mode, content):
        text = instructions(_req(mode, content), Workspace())
        assert "changes to the prompt's text" in text
        assert "knowledge or tools" in text

    @pytest.mark.parametrize("mode,content", [("write", ""), ("improve", PERSONA)])
    def test_hand_offs_say_where_to_go_not_promise_a_transfer(self, mode, content):
        text = instructions(_req(mode, content), Workspace())
        assert "can't transfer the chat to a person" in text
        assert "never \"I'll connect you\"" in text

    def test_the_first_round_fits_the_question_cap(self):
        text = instructions(_req("write", ""), Workspace())
        assert "one round of at most 3 questions" in text
        assert "Don't ask about off-limits topics" in text
        assert "off-limits topics as a pick-any question" not in text

    def test_a_second_round_asks_for_the_details_a_pick_needs(self):
        text = instructions(_req("write", ""), Workspace())
        for rule in ("a detail only the user knows", "the email address", "the form or page link",
                     "how people reach a person", "only for what the user picked"):
            assert rule in text, rule

    def test_a_person_is_offered_as_a_way_to_reach_one(self):
        assert "a person (live chat or phone)" in instructions(_req("write", ""), Workspace())

    @pytest.mark.parametrize("mode,content", [("write", ""), ("improve", PERSONA)])
    def test_suggestions_build_on_the_users_choices(self, mode, content):
        text = instructions(_req(mode, content), Workspace())
        assert "Build on what the user said and chose" in text
        assert "never suggest replacing it" in text

    def test_it_is_registered(self):
        assert get_recipe("prompt") is PROMPT_RECIPE

    def test_it_reads_no_workspace(self):
        assert PROMPT_RECIPE.reads_workspace is False


@pytest.mark.unit
class TestImprove:
    def test_edits_are_applied_in_text_order(self):
        proposal = _improve([
            _edit("Be polite and concise.", "Be polite and concise. Never quote a price.", "You asked."),
            _edit("Use the context below to answer. Today is a good day.\n", "", "DocsGPT adds the date."),
        ])
        assert proposal["mode"] == "improve"
        assert [e["id"] for e in proposal["edits"]] == ["e1", "e2"]
        assert proposal["edits"][0]["find"].startswith("Use the context")
        assert _applied(proposal) == (
            "You answer customer questions for Meridian Freight Group.\n"
            "Be polite and concise. Never quote a price."
        )
        assert proposal["checks"] == [] and proposal["warnings"] == []

    def test_the_rewritten_text_is_not_sent(self):
        # The review applies the edits itself; the whole text would come back with every later message.
        proposal = _improve([_edit("Be polite", "Be warm")])
        assert set(proposal) == {"mode", "message", "edits", "warnings", "checks", "suggestions"}

    def test_a_find_that_is_missing_goes_back_to_the_model(self):
        with pytest.raises(ProposalInvalid, match="not found"):
            _improve([_edit("Be rude.", "Be kind.")])

    def test_a_find_that_occurs_twice_goes_back_to_the_model(self):
        with pytest.raises(ProposalInvalid, match="2 times"):
            _improve([_edit("o", "O")], content="one two")

    def test_overlapping_edits_go_back_to_the_model(self):
        with pytest.raises(ProposalInvalid, match="overlap"):
            _improve([_edit("Be polite", "Be warm"), _edit("polite and concise", "brief")])

    def test_no_op_edits_are_dropped(self):
        proposal = _improve([_edit("Be polite", "Be polite")])
        assert proposal["edits"] == []

    def test_too_many_edits(self):
        content = " ".join(f"w{i}." for i in range(MAX_EDITS + 2))
        with pytest.raises(ProposalInvalid, match="at most"):
            _improve([_edit(f"w{i}.", f"x{i}.") for i in range(MAX_EDITS + 1)], content=content)

    def test_an_edit_needs_a_reason(self):
        with pytest.raises(ProposalInvalid, match="reason"):
            _improve([_edit("Be polite", "Be warm", reason="  ")])

    def test_emptying_the_prompt_is_refused(self):
        with pytest.raises(ProposalInvalid, match="empty"):
            _improve([_edit(PERSONA, "")])

    def test_switching_a_persona_to_a_template_is_flagged(self):
        proposal = _improve([_edit("Be polite and concise.", "Be polite. Company: {{ passthrough.company }}")],
                            messages=("Use {{ passthrough.company }}",))
        assert proposal["checks"] == ["to_template"]

    def test_switching_a_template_to_a_persona_is_flagged(self):
        proposal = _improve([_edit(" {{ system.date }}", "")], content="Hi. Today {{ system.date }}")
        assert proposal["checks"] == ["to_persona"]

    def test_removing_boundaries_or_citations_from_a_template_is_flagged(self):
        template = compose_preset("default")
        boundaries = template[template.index("## Boundaries"):template.index("## Boundaries") + 200]
        citations = "{% if source.citation_rules %}\n{{ source.citation_rules }}\n\n{% endif %}\n"
        assert citations in template
        proposal = _improve([_edit(boundaries, ""), _edit(citations, "")], content=template)
        assert proposal["checks"] == ["boundaries_removed", "citations_removed"]

    def test_a_result_that_does_not_parse_goes_back_to_the_model(self):
        with pytest.raises(ProposalInvalid, match="parse"):
            _improve([_edit("Hi {{ system.date }}", "Hi {{ system.date }} {% if x %}")], content="Hi {{ system.date }}")

    def test_a_prompt_that_never_parsed_is_not_blamed_on_the_edit(self):
        content = "Hi {{ system.date }} {% here. Be brief."
        proposal = _improve([_edit("Be brief.", "Be brief and kind.")], content=content)
        assert _applied(proposal, content) == "Hi {{ system.date }} {% here. Be brief and kind."

    @pytest.mark.parametrize("text", ["Explain Liquid tags such as {% for %}.", "Say {# hi #}.", "Write {{ alone."])
    def test_plain_text_with_braces_is_not_parsed_as_a_template(self, text):
        # Only a text with both {{ and }} is rendered as a template; the rest reaches the model as written.
        proposal = _improve([_edit("Be polite and concise.", text)])
        assert _applied(proposal).endswith(text)
        written = validate({"name": "Liquid", "content": text}, _req("write", "", "Write it"), Workspace())
        assert written["content"] == text

    def test_tool_variables_need_the_users_ask(self):
        edit = [_edit("Be polite and concise.", "Memory: {{ tools.memory.memory_view }}")]
        with pytest.raises(ProposalInvalid, match="tools"):
            _improve(edit)
        asked = _improve(edit, messages=("Add {{ tools.memory.memory_view }}",))
        assert "memory_view" in asked["edits"][0]["replace"]

    def test_an_edit_that_adds_a_placeholder_goes_back_to_the_model(self):
        with pytest.raises(ProposalInvalid, match=r"\[support email\]"):
            _improve([_edit("Be polite and concise.", "Be polite and concise. Send people to [support email].")])
        # A blank the prompt already had isn't blamed on an edit elsewhere.
        content = PERSONA + "\nEmail [support email] for help."
        proposal = _improve([_edit("Be polite and concise.", "Be warm.")], content=content)
        assert proposal["edits"][0]["replace"] == "Be warm."

    def test_an_edit_that_drops_the_documents_marker_goes_back_to_the_model(self):
        content = "You answer from these pages.\n\n{summaries}"
        with pytest.raises(ProposalInvalid, match=r"\{summaries\}"):
            _improve([_edit("\n\n{summaries}", "")], content=content)
        proposal = _improve([_edit("{summaries}", "{{ source.summaries }}")], content=content)
        assert proposal["edits"][0]["replace"] == "{{ source.summaries }}"

    def test_suggestions_come_with_the_edits(self):
        proposal = _improve([_edit("Be polite", "Be warm")], suggestions=["Add a hand-off"], assumptions=["x"])
        assert proposal["suggestions"] == ["Add a hand-off"]
        assert "assumptions" not in proposal

    def test_a_prompt_over_the_drafting_cap_takes_edits_anywhere_that_do_not_make_it_longer(self):
        long = "Be brief.\n" + "x" * CONTENT_MAX + "\nThe end."
        proposal = _improve([_edit("The end.", "Thanks.")], content=long)
        assert _applied(proposal, long) == "Be brief.\n" + "x" * CONTENT_MAX + "\nThanks."
        with pytest.raises(ProposalInvalid, match="already over"):
            _improve([_edit("The end.", "The very end.")], content=long)

    def test_a_near_total_rewrite_at_the_cap_fits_the_event_limit(self):
        # The largest improve event: every edit at its longest, in text that JSON escaping doubles.
        size = CONTENT_MAX // MAX_EDITS
        chunks = [f"{i:02d}" + '"' * (size - 2) for i in range(MAX_EDITS)]
        edits = [_edit(chunk, chunk[:2] + "\\" * (size - 2), '"' * 300) for chunk in chunks]
        proposal = _improve(edits, content="".join(chunks), warnings=['"' * 300] * 3,
                            suggestions=['"' * 120] * 3, message='"' * 600)
        assert len(proposal["edits"]) == MAX_EDITS
        assert echo_length({"type": "proposal", "proposal": proposal}) <= EVENT_CHARS

    def test_model_warnings_are_kept_and_capped(self):
        proposal = _improve([], warnings=["One", "", "Two", "Three", "Four"])
        assert proposal["warnings"] == ["One", "Two", "Three"]


@pytest.mark.unit
class TestWrite:
    def _write(self, content, name="HR handbook assistant", messages=(), **extra):
        args = {"message": "Wrote it.", "name": name, "content": content, "reason": "A persona.", **extra}
        return validate(args, _req("write", "", *(messages or ("HR helper",))), Workspace())

    def test_a_persona_is_returned(self):
        proposal = self._write("You help employees with the HR handbook.")
        assert proposal == {
            "mode": "write", "message": "Wrote it.", "name": "HR handbook assistant",
            "content": "You help employees with the HR handbook.", "reason": "A persona.",
            "warnings": [], "checks": [],
            "assumptions": [], "suggestions": [],
        }

    def test_assumptions_and_suggestions_are_cleaned_and_capped(self):
        proposal = self._write(
            "You help employees.",
            assumptions=["Hand-offs go to HR.", " ", "x" * 500, "Three", "Four"],
            suggestions=["Add office hours", "add office hours", "Make it shorter", "Four", "Five"],
        )
        assert proposal["assumptions"][:2] == ["Hand-offs go to HR.", "x" * 199 + "…"]
        assert len(proposal["assumptions"]) == 3
        assert proposal["suggestions"] == ["Add office hours", "Make it shorter", "Four"]

    @pytest.mark.parametrize("name,content", [("", "x"), ("N", ""), ("x" * 101, "x"), ("N", "Hi {{ broken }} {% if x %}")])
    def test_fixable_problems_go_back_to_the_model(self, name, content):
        with pytest.raises(ProposalInvalid):
            self._write(content, name=name)

    def test_tool_variables_need_the_users_ask(self):
        with pytest.raises(ProposalInvalid, match="tools"):
            self._write("Memory: {{ tools.memory.memory_view }}")

    def test_a_new_text_that_does_not_parse_is_refused_even_when_the_current_one_never_parsed(self):
        # The edit exemption keeps the user's own stray {% in place; a whole new text is the model's alone.
        current = "Hi {{ system.date }} {% here. Be brief."
        args = {"message": "Wrote it.", "name": "N", "content": "Hi {{ system.date }} {% if x %}", "reason": "R."}
        with pytest.raises(ProposalInvalid) as raised:
            validate(args, _req("write", current, "Rewrite it"), Workspace())
        assert raised.value.problems == [TEMPLATE_PROBLEM]

    def test_a_template_is_flagged(self):
        proposal = self._write("Today is {{ system.date }}.", messages=("Put {{ system.date }} in it",))
        assert proposal["checks"] == ["to_template"]


@pytest.mark.unit
class TestTurn:
    def _run(self, *answers, req=None):
        fake = FakeLLM(*answers)
        events = list(run_draft(req or _req(), PROMPT_RECIPE, Workspace(), MODEL, llm_factory=fake.factory))
        return fake, events

    def test_write_may_ask_with_a_typed_question(self):
        req = _req("write", "", "Website chat for customers", starter="website")
        fake, events = self._run(calls(tool_call("ask_user", {"questions": [
            {"text": "Which company is it for?", "options": [], "placeholder": "e.g. Meridian Freight"},
            {"text": "Where should it send people?", "options": ["Support email", "Live chat"]},
        ]})), req=req)
        assert "ask_user" in [t["function"]["name"] for t in fake.calls[0]["tools"]]
        assert events[-1]["type"] == "questions"
        assert events[-1]["questions"][0]["options"] == []

    def test_a_skipped_round_drafts_without_asking(self):
        req = _req("write", "", "Website chat for customers", starter="website", skip_questions=True)
        fake, events = self._run(calls(tool_call("submit_proposal", {
            "message": "Wrote it.", "name": "Website chat", "content": "You help visitors.", "reason": "r",
            "assumptions": ["Hand-offs go to the support team."]})), req=req)
        assert [t["function"]["name"] for t in fake.calls[0]["tools"]] == ["submit_proposal"]
        assert events[-1]["proposal"]["assumptions"] == ["Hand-offs go to the support team."]

    def test_improve_may_ask_for_a_missing_detail(self):
        fake, events = self._run(calls(tool_call("ask_user", {"questions": [
            {"text": "Which email should it give?", "options": [], "placeholder": "e.g. support@northwind.com"}]})),
            req=_req("improve", PERSONA, "Add a hand-off to humans"))
        assert [t["function"]["name"] for t in fake.calls[0]["tools"]] == ["ask_user", "submit_proposal"]
        assert events[-1]["type"] == "questions"

    def test_a_skipped_improve_round_only_proposes(self):
        fake, events = self._run(calls(tool_call("submit_proposal", {
            "message": "Done.", "edits": [_edit("Be polite", "Be warm")]})), req=_req(skip_questions=True))
        assert [t["function"]["name"] for t in fake.calls[0]["tools"]] == ["submit_proposal"]
        assert events[-1]["type"] == "proposal"
        assert events[-1]["proposal"]["edits"][0]["replace"] == "Be warm"

    def test_a_long_prompts_proposal_is_handed_over_and_taken_back(self):
        # The panel sends the proposal back as the next request's assistant message.
        content = "Line.\n" * ((READ_MAX - 10) // 6) + "The end."
        _, events = self._run(calls(tool_call("submit_proposal", {
            "message": "Done.", "edits": [_edit("The end.", "Thanks.")]})), req=_req(content=content))
        assert events[-1]["type"] == "proposal"
        echoed = json.dumps(events[-1], ensure_ascii=False, separators=(",", ":"))
        history = [{"role": "user", "content": "x"}, {"role": "assistant", "content": echoed},
                   {"role": "user", "content": "y"}]
        assert parse_messages(history)[1]["content"] == echoed

    def test_a_bad_edit_is_retried_once_then_invalid_output(self):
        bad = calls(tool_call("submit_proposal", {"message": "x", "edits": [_edit("Nope", "Yes")]}))
        fake, events = self._run(bad, bad)
        assert len(fake.calls) == 2
        assert "not found" in fake.calls[1]["messages"][-1]["content"]
        assert events[-1] == {"type": "error", "code": "invalid_output",
                              "message": "The draft didn't come out right. Try again, or rephrase your request."}

    def test_a_template_that_does_not_parse_is_retried_then_accepted(self):
        req = _req("write", "", "HR helper")
        bad = calls(tool_call("submit_proposal", {"message": "x", "name": "HR", "content": "Hi {{ x }} {% if", "reason": "r"}))
        good = calls(tool_call("submit_proposal", {"message": "x", "name": "HR", "content": "Hi there", "reason": "r"}))
        fake, events = self._run(bad, good, req=req)
        assert "parse" in fake.calls[1]["messages"][-1]["content"]
        assert events[-1]["proposal"]["content"] == "Hi there"


@pytest.mark.unit
def test_a_prompt_already_over_the_cap_takes_edits_that_do_not_make_it_longer():
    from docsgpt.drafter.prompt_edits import apply_edits, CONTENT_MAX

    long = "Be brief. " + "x" * CONTENT_MAX
    _, shorter = apply_edits(long, [{"find": "Be brief. ", "replace": "", "reason": "Shorter."}])
    assert len(shorter) == CONTENT_MAX
    _, same = apply_edits(long, [{"find": "Be brief.", "replace": "Be kind.", "reason": "Kinder."}])
    assert same.startswith("Be kind.")
    with pytest.raises(ProposalInvalid, match="longer"):
        apply_edits(long, [{"find": "Be brief.", "replace": "Be brief and kind.", "reason": "Kinder."}])
    with pytest.raises(ProposalInvalid, match="at most"):
        apply_edits("Be brief.", [{"find": "Be brief.", "replace": "x" * (CONTENT_MAX + 1), "reason": "Long."}])


@pytest.mark.unit
def test_an_edits_replacement_loses_invisible_characters_but_keeps_its_line_breaks():
    from docsgpt.drafter.prompt_edits import apply_edits

    edits, result = apply_edits("You help.", [
        {"find": "You help.", "replace": "You help.\n- Be​ kind\x07.‮", "reason": "Adds a rule."},
    ])
    assert result == "You help.\n- Be kind."
    assert edits[0]["replace"] == "You help.\n- Be kind."
