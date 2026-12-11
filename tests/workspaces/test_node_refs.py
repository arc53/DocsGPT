"""The node ref transformer: a caller's retention policy decides what an agent node keeps when its workflow
changes hands; the transformer applies it the same way for every caller."""

from __future__ import annotations

from docsgpt.workspaces.node_refs import NodeRetention, node_transform, retain_node_refs


def _retention(**overrides) -> NodeRetention:
    kept = {"t-keep", "s-keep", "m-keep", "t-new", "s-new", "m-new"}
    fields = {
        "keep_tool": lambda v: v in kept,
        "keep_source": lambda v: v in kept,
        "keep_folders": lambda folders: [f for f in folders if f == "f-keep"],
        "keep_model": lambda v: v in kept,
    }
    fields.update(overrides)
    return NodeRetention(**fields)


class TestRetainNodeRefs:
    def test_an_ask_person_step_forgets_the_people_it_named(self):
        nested = {"config": {"message": "m", "ask": {"mode": "people", "role": "admin", "people": ["lena"]}}}
        assert retain_node_refs("ask_person", nested, _retention()) == {
            "config": {"message": "m", "ask": {"mode": "roles", "role": "admin", "people": []}},
        }
        flat = {"ask": {"mode": "roles", "role": "editor"}}
        assert retain_node_refs("ask_person", flat, _retention()) == {"ask": {"mode": "roles", "role": "editor"}}

    def test_in_personal_an_ask_person_step_asks_whoever_started_the_run(self):
        # Personal has nobody else to ask: roles or people there are refused on save, and the builder can't
        # change them.
        for ask in ({"mode": "roles", "role": "editor"}, {"mode": "people", "role": "admin", "people": ["lena"]}):
            config = {"config": {"message": "m", "ask": dict(ask)}}
            out = retain_node_refs("ask_person", config, _retention(personal=True))
            assert out["config"]["ask"]["mode"] == "starter"
            assert out["config"]["ask"].get("people", []) == []
        kept = {"ask": {"mode": "starter"}}
        assert retain_node_refs("ask_person", kept, _retention(personal=True)) == {"ask": {"mode": "starter"}}

    def test_an_adopter_in_personal_gets_a_personal_policy(self):
        from docsgpt.workspaces.node_refs import adoption_retention

        assert adoption_retention(None, "lena").personal is True
        assert adoption_retention(None, "__team__11111111-1111-1111-1111-111111111111").personal is False

    def test_only_agent_nodes_change(self):
        config = {"tools": ["t-drop"], "model_id": "m-drop"}
        assert retain_node_refs("start", config, _retention()) == {"tools": ["t-drop"], "model_id": "m-drop"}

    def test_kept_refs_keep_their_order_and_the_rest_go(self):
        config = {"tools": ["t-drop", "t-keep", None, ""], "sources": ["s-keep", "s-drop"],
                  "folders": ["f-drop", "f-keep"], "model_id": "m-drop"}
        assert retain_node_refs("agent", config, _retention()) == {
            "tools": ["t-keep"], "sources": ["s-keep"], "folders": ["f-keep"], "model_id": None,
        }

    def test_a_single_ref_is_read_as_a_list(self):
        config = {"sources": "s-keep", "folders": "f-keep"}
        assert retain_node_refs("agent", config, _retention()) == {"sources": ["s-keep"], "folders": ["f-keep"]}

    def test_empty_fields_stay_as_they_are(self):
        config = {"tools": [], "sources": None, "model_id": ""}
        assert retain_node_refs("agent", config, _retention()) == {"tools": [], "sources": None, "model_id": ""}

    def test_refs_are_resolved_before_they_are_checked(self):
        swaps = {("tool", "t-old"): "t-new", ("source", "s-old"): "s-new", ("model", "m-old"): "m-new"}
        retention = _retention(resolve=lambda kind, value: swaps.get((kind, value), value))
        config = {"tools": ["t-old", "t-keep"], "sources": ["s-old"], "model_id": "m-old"}
        assert retain_node_refs("agent", config, retention) == {
            "tools": ["t-new", "t-keep"], "sources": ["s-new"], "model_id": "m-new",
        }

    def test_a_saved_prompt_the_new_owner_cant_keep_goes(self):
        # The step then runs its own text (``system_prompt``), which stays.
        retention = _retention(keep_prompt=lambda v: v == "p-keep")
        dropped = {"config": {"prompt_id": "p-drop", "system_prompt": "own text"}, "prompt_id": "p-flat"}
        assert node_transform(retention)("agent", dropped) == {"config": {"prompt_id": None, "system_prompt": "own text"}}
        kept = {"prompt_id": "p-keep"}
        assert retain_node_refs("agent", kept, retention) == {"prompt_id": "p-keep"}

    def test_prompts_are_kept_unless_the_policy_says_otherwise(self):
        assert retain_node_refs("agent", {"prompt_id": "anything"}, _retention()) == {"prompt_id": "anything"}

    def test_adoption_keeps_presets_and_prompts_the_adopter_can_use(self, pg_conn):
        from docsgpt.storage.db.repositories.prompts import PromptsRepository
        from docsgpt.workspaces.node_refs import adoption_retention

        mine = str(PromptsRepository(pg_conn).create("lena", "mine", "x")["id"])
        theirs = str(PromptsRepository(pg_conn).create("someone", "theirs", "y")["id"])
        retention = adoption_retention(pg_conn, "lena")
        assert retention.keep_prompt("creative") and retention.keep_prompt(mine)
        assert not retention.keep_prompt(theirs)

    def test_nested_settings_drop_their_flat_leftovers(self):
        config = {"config": {"tools": ["t-keep"]}, "tools": ["t-drop"], "sources": ["s-keep"], "title": "x"}
        assert node_transform(_retention())("agent", config) == {"config": {"tools": ["t-keep"]}, "title": "x"}
