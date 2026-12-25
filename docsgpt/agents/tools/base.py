from abc import ABC, abstractmethod
from typing import Any, ClassVar, Dict, Optional


class Tool(ABC):
    internal: bool = False
    #: Per action name, its ``returns`` schema and ``annotations`` (see ``action_contracts``).
    action_contracts: ClassVar[Dict[str, Dict[str, Any]]] = {}
    #: Output tokens an answer needs when it calls this tool with long arguments (a whole page). While the tool is
    #: offered, a provider that applies a default output limit gets this one instead, lowered to the model's own
    #: ``max_output_tokens``; a limit the caller set stands. None keeps the default.
    output_tokens: ClassVar[Optional[int]] = None
    #: Tell the client as soon as the model begins a call (``tool_call_started``): its arguments take long to write.
    announces_start: ClassVar[bool] = False

    @abstractmethod
    def execute_action(self, action_name: str, **kwargs):
        pass

    @abstractmethod
    def get_actions_metadata(self):
        """
        Returns a list of JSON objects describing the actions supported by the tool.
        """
        pass

    @abstractmethod
    def get_config_requirements(self):
        """
        Returns a dictionary describing the configuration requirements for the tool.
        """
        pass
