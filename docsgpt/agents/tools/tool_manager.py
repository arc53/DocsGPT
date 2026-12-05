import importlib
import inspect
import os
import pkgutil
from typing import Optional, Type

from docsgpt.agents.tools.base import Tool


def tool_class(tool_name: str) -> Optional[Type[Tool]]:
    """The Tool class run for ``tool_name``: the one its module defines, else the first one it imports."""
    module = importlib.import_module(f"docsgpt.agents.tools.{tool_name}")
    found = [
        obj for _name, obj in inspect.getmembers(module, inspect.isclass) if issubclass(obj, Tool) and obj is not Tool
    ]
    own = [obj for obj in found if obj.__module__ == getattr(module, "__name__", None)]
    return (own or found or [None])[0]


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

    def load_tool(self, tool_name, tool_config, user_id=None):
        self.config[tool_name] = tool_config
        obj = tool_class(tool_name)
        if obj is None:
            return None
        if (
            tool_name
            in {
                "mcp_tool",
                "notes",
                "memory",
                "todo_list",
                "scheduler",
                "remote_device",
                "code_executor",
                "artifact_generator",
                "read_document",
                "check_job",
                "monitor",
            }
            and user_id
        ):
            return obj(tool_config, user_id)
        return obj(tool_config)

    def execute_action(self, tool_name, action_name, user_id=None, **kwargs):
        if tool_name not in self.tools:
            raise ValueError(f"Tool '{tool_name}' not loaded")
        if (
            tool_name
            in {
                "mcp_tool",
                "memory",
                "todo_list",
                "notes",
                "scheduler",
                "remote_device",
                "code_executor",
                "artifact_generator",
                "read_document",
            }
            and user_id
        ):
            tool_config = self.config.get(tool_name, {})
            tool = self.load_tool(tool_name, tool_config, user_id)
            return tool.execute_action(action_name, **kwargs)
        return self.tools[tool_name].execute_action(action_name, **kwargs)

    def get_all_actions_metadata(self):
        metadata = []
        for tool in self.tools.values():
            metadata.extend(tool.get_actions_metadata())
        return metadata
