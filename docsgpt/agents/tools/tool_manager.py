import importlib
import inspect
import os
import pkgutil
from typing import Any, Dict, Optional, Type

from docsgpt.agents.tools.base import Tool


def tool_class(tool_name: str) -> Optional[Type[Tool]]:
    """The Tool class run for ``tool_name``: the one its module defines, else the first one it imports."""
    module = importlib.import_module(f"docsgpt.agents.tools.{tool_name}")
    found = [
        obj for _name, obj in inspect.getmembers(module, inspect.isclass) if issubclass(obj, Tool) and obj is not Tool
    ]
    own = [obj for obj in found if obj.__module__ == getattr(module, "__name__", None)]
    return (own or found or [None])[0]


def tool_output_tokens(tool_name: str) -> Optional[int]:
    """The output room the tool ``tool_name`` asks for (``Tool.output_tokens``), or None."""
    try:
        return getattr(tool_class(tool_name), "output_tokens", None)
    except ImportError:
        return None


def tool_announces_start(tool_name: str) -> bool:
    """Whether the client is told when the model begins a call of ``tool_name`` (``Tool.announces_start``)."""
    try:
        return getattr(tool_class(tool_name), "announces_start", False)
    except ImportError:
        return False


def accepts_user_id(tool_cls: Type[Tool]) -> bool:
    """Whether ``tool_cls``'s constructor takes a ``user_id`` keyword argument.

    True for a ``user_id`` parameter that can be passed by keyword, or for
    ``**kwargs``. A class whose signature can't be read gets no user id.

    Args:
        tool_cls: The tool class ``ToolManager`` is about to build.

    Returns:
        True when ``tool_cls(config, user_id=...)`` is a valid call.
    """
    try:
        params = inspect.signature(tool_cls).parameters
    except (TypeError, ValueError):
        return False
    named = params.get("user_id")
    if named is not None and named.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


class ToolManager:
    def __init__(self, config):
        self.config = config
        self.tools = {}
        self.load_tools()

    def load_tools(self):
        tools_dir = os.path.join(os.path.dirname(__file__))
        for finder, name, ispkg in pkgutil.iter_modules([tools_dir]):
            if name == "base" or name.startswith("__"):
                continue
            obj = tool_class(name)
            if obj is not None and not obj.internal:
                self.tools[name] = obj(self.config.get(name, {}))

    def load_tool(self, tool_name: str, tool_config: Dict[str, Any], user_id: Optional[str] = None) -> Optional[Tool]:
        """Build the tool ``tool_name`` from ``tool_config``.

        Args:
            tool_name: The tool's module name under ``docsgpt/agents/tools``.
            tool_config: The tool's configuration, also stored on the manager.
            user_id: The caller's user id. Passed as ``user_id`` when the tool's
                constructor accepts it (see ``accepts_user_id``); left out otherwise.

        Returns:
            The tool instance, or None when the module defines no tool class.
        """
        self.config[tool_name] = tool_config
        obj = tool_class(tool_name)
        if obj is None:
            return None
        if user_id and accepts_user_id(obj):
            return obj(tool_config, user_id=user_id)
        return obj(tool_config)

    def get_all_actions_metadata(self):
        metadata = []
        for tool in self.tools.values():
            metadata.extend(tool.get_actions_metadata())
        return metadata
