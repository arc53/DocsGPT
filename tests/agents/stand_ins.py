"""Stand-ins shared by the workflow tests."""


class StandInNodeAgent:
    """What the workflow engine calls on a step's agent besides ``gen``, for an agent without guardrails."""

    def bind_guardrail_message_id(self, message_id):
        pass

    def flush_guardrail_audit(self):
        pass
