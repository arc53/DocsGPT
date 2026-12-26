"""``agents.config.memory``: defaults, independence, persistence, and that it is not policy."""

from __future__ import annotations

import itertools

import pytest

from docsgpt.api.user.agents.routes import _policy_changed, normalize_agent_config
from docsgpt.guardrails.config import AgentConfig, memory_config_of
from docsgpt.storage.db.repositories.agents import AgentsRepository

from .test_analytics_config import _put, app  # noqa: F401  (the route harness and its fixture)

DEFAULTS = {"update_after_conversation": False, "save_before_compression": False, "search": True}


@pytest.mark.unit
class TestValues:
    def test_a_new_and_an_older_agent_get_the_defaults(self):
        assert normalize_agent_config({})["memory"] == DEFAULTS
        for stored in (None, {}, {"guardrails": {}}, {"memory": None}, {"memory": "x"}):
            assert memory_config_of(stored).model_dump() == DEFAULTS
            assert AgentConfig.parse(stored).memory.model_dump() == DEFAULTS

    @pytest.mark.parametrize("values", list(itertools.product([True, False], repeat=3)))
    def test_every_combination_is_kept(self, values):
        memory = dict(zip(DEFAULTS, values))
        assert normalize_agent_config({"memory": memory})["memory"] == memory

    @pytest.mark.parametrize("bad", [{"search": "yes"}, {"search": 1}, {"other": True}, [], None])
    def test_anything_but_a_switch_is_refused(self, bad):
        with pytest.raises(ValueError):
            normalize_agent_config({"memory": bad})

    @pytest.mark.parametrize("name", list(DEFAULTS))
    def test_an_update_of_one_leaves_the_others(self, name):
        stored = {"memory": {k: not v for k, v in DEFAULTS.items()}}
        updated = normalize_agent_config({"memory": {name: DEFAULTS[name]}}, stored)["memory"]
        assert updated == {**stored["memory"], name: DEFAULTS[name]}

    def test_an_update_that_does_not_mention_memory_keeps_it(self):
        stored = {"memory": {**DEFAULTS, "update_after_conversation": True}}
        assert normalize_agent_config({"analytics": {"enabled": False}}, stored)["memory"] == stored["memory"]

    def test_a_broken_switch_reads_as_its_default_and_the_rest_are_kept(self):
        assert memory_config_of({"memory": {"search": "x", "update_after_conversation": True}}).model_dump() == {
            **DEFAULTS, "update_after_conversation": True,
        }

    def test_it_is_not_policy(self):
        assert not _policy_changed({"config": {}}, {"config": normalize_agent_config({"memory": {"search": False}})})


def test_the_update_route_saves_it(app, pg_conn):  # noqa: F811
    agent = AgentsRepository(pg_conn).create("owner", "a", "draft", config={})
    agent_id = str(agent["id"])
    for body, expected in (
        ({"update_after_conversation": True}, {**DEFAULTS, "update_after_conversation": True}),
        ({"search": False}, {**DEFAULTS, "update_after_conversation": True, "search": False}),
    ):
        response = _put(app, pg_conn, "owner", agent_id, {"config": {"memory": body}})
        assert response.status_code == 200, response.json
        assert AgentsRepository(pg_conn).get_by_id(agent_id)["config"]["memory"] == expected
    assert _put(app, pg_conn, "owner", agent_id, {"config": {"memory": {"search": "no"}}}).status_code == 400
