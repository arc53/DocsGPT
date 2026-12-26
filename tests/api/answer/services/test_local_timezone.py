"""A chat turn's local time zone: the one the request names, else UTC.

The web app sends the browser's zone as ``timezone``; it fills
``{{ system.local_date }}``, ``{{ system.local_time }}`` and
``{{ system.timezone }}``. A request with no zone, or a name that is no
known zone, renders them in UTC and never fails.
"""

from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


def _create_agent(data):
    """Build a chat turn's agent for ``data``; return (rendered prompt, the agent)."""
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    sp = StreamProcessor(request_data=data, decoded_token={"sub": "u"})
    sp._get_prompt_content = MagicMock(return_value="Zone: {{ system.timezone }}")
    sp.agent_config = {"agent_type": "classic", "prompt_id": "custom", "user_api_key": None}
    sp.model_id = "m1"
    sp.source = {}
    agent_kwargs = {}
    agent = MagicMock(name="agent")

    def capture(_agent_type, **kwargs):
        agent_kwargs.update(kwargs)
        return agent

    with patch(
        "docsgpt.api.answer.services.stream_processor.get_provider_from_model_id",
        return_value="openai",
    ), patch(
        "docsgpt.api.answer.services.stream_processor.get_api_key_for_provider",
        return_value="key",
    ), patch("docsgpt.llm.llm_creator.LLMCreator.create_llm", return_value=MagicMock()), patch(
        "docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler",
        return_value=MagicMock(),
    ), patch(
        "docsgpt.agents.agent_creator.AgentCreator.create_agent", side_effect=capture
    ), patch.object(StreamProcessor, "_enabled_tool_names", return_value=set()):
        sp.create_agent()
    return agent_kwargs["prompt"], agent


def test_the_requests_zone_fills_the_local_variables():
    prompt, agent = _create_agent({"timezone": "Asia/Tokyo"})
    assert prompt == "Zone: Asia/Tokyo"
    # A workflow agent's steps render with the same zone.
    assert agent.local_timezone == "Asia/Tokyo"


@pytest.mark.parametrize("zone", [None, "", "Not/AZone", "../../etc/passwd", 7])
def test_no_zone_or_an_unknown_one_renders_utc(zone):
    data = {} if zone is None else {"timezone": zone}
    prompt, agent = _create_agent(data)
    assert prompt == "Zone: UTC"
    assert agent.local_timezone is None
