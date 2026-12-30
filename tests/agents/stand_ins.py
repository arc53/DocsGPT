"""Stand-ins shared by the workflow tests."""

from types import SimpleNamespace

from docsgpt.guardrails.config import GuardrailsConfig


class StandInNodeAgent:
    """What the workflow engine calls on a step's agent besides ``gen``, for an agent without guardrails."""

    def bind_guardrail_message_id(self, message_id):
        pass

    def flush_guardrail_audit(self):
        pass


class StandInRunAgent(SimpleNamespace):
    """The workflow agent an engine runs for, with the attributes a test gives it and no guardrails."""

    guardrails_config = GuardrailsConfig()

    def _screen_tool_hits(self, docs, *, whole_labels=False):
        return docs
