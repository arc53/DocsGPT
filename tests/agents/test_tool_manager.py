import os
import pkgutil
from unittest.mock import Mock, patch

import pytest
from docsgpt.agents.tools import tool_manager as tool_manager_module
from docsgpt.agents.tools.base import Tool
from docsgpt.agents.tools.tool_manager import ToolManager


class MockTool(Tool):
    def __init__(self, config):
        self.config = config

    def execute_action(self, action_name: str, **kwargs):
        return f"Executed {action_name} with {kwargs}"

    def get_actions_metadata(self):
        return [{"name": "test_action", "description": "Test action"}]

    def get_config_requirements(self):
        return {"required": ["api_key"]}


class UserTool(MockTool):
    def __init__(self, config, user_id="default"):
        super().__init__(config)
        self.user_id = user_id


class KwargsTool(MockTool):
    def __init__(self, config, **kwargs):
        super().__init__(config)
        self.kwargs = kwargs


def _empty_manager() -> ToolManager:
    with patch("docsgpt.agents.tools.tool_manager.pkgutil.iter_modules", return_value=[]):
        return ToolManager({})


@pytest.mark.unit
class TestToolManager:

    @patch("docsgpt.agents.tools.tool_manager.pkgutil.iter_modules")
    def test_tool_manager_initialization(self, mock_iter):
        mock_iter.return_value = []

        config = {"tool1": {"key": "value"}}
        manager = ToolManager(config)

        assert manager.config == config
        assert isinstance(manager.tools, dict)

    @patch("docsgpt.agents.tools.tool_manager.pkgutil.iter_modules")
    @patch("docsgpt.agents.tools.tool_manager.importlib.import_module")
    def test_load_tools_skips_base_and_private(self, mock_import, mock_iter):
        mock_iter.return_value = [
            (None, "base", False),
            (None, "__init__", False),
            (None, "__pycache__", False),
            (None, "valid_tool", False),
        ]

        mock_module = Mock()
        mock_module.MockTool = MockTool
        mock_import.return_value = mock_module

        manager = ToolManager({})

        assert "base" not in manager.tools
        assert "__init__" not in manager.tools

    @patch("docsgpt.agents.tools.tool_manager.pkgutil.iter_modules")
    def test_load_tools_creates_tool_instances(self, mock_iter):
        mock_iter.return_value = []

        manager = ToolManager({})

        mock_tool = MockTool({"test": "config"})
        manager.tools["mock_tool"] = mock_tool

        assert "mock_tool" in manager.tools
        assert isinstance(manager.tools["mock_tool"], MockTool)
        assert manager.tools["mock_tool"].config == {"test": "config"}

    def test_load_tool_with_user_id(self):
        with patch(
            "docsgpt.agents.tools.tool_manager.pkgutil.iter_modules",
            return_value=[],
        ):
            manager = ToolManager({})
        tool = MockTool({"key": "value"})
        assert tool.config == {"key": "value"}

        manager.config["test_tool"] = {"key": "value"}
        assert "test_tool" in manager.config

    def test_load_tool_without_user_id(self):
        tool = MockTool({"api_key": "test123"})

        assert isinstance(tool, MockTool)
        assert tool.config == {"api_key": "test123"}

        assert hasattr(tool, "execute_action")
        assert hasattr(tool, "get_actions_metadata")

    @patch("docsgpt.agents.tools.tool_manager.pkgutil.iter_modules")
    def test_load_tool_updates_config(self, mock_iter):
        mock_iter.return_value = []

        manager = ToolManager({})
        new_config = {"new_key": "new_value"}

        manager.config["test_tool"] = new_config

        assert manager.config["test_tool"] == new_config
        assert "test_tool" in manager.config

    def test_load_tool_passes_user_id_to_a_custom_tool_that_takes_it(self):
        """A tool outside the built-ins gets the user id when its constructor names ``user_id``."""
        manager = _empty_manager()
        with patch("docsgpt.agents.tools.tool_manager.tool_class", return_value=UserTool):
            tool = manager.load_tool("my_custom_tool", {"key": "value"}, user_id="user123")
        assert tool.config == {"key": "value"}
        assert tool.user_id == "user123"

    def test_load_tool_passes_user_id_to_a_kwargs_constructor(self):
        """A constructor that takes ``**kwargs`` accepts ``user_id`` too, so it gets it."""
        manager = _empty_manager()
        with patch("docsgpt.agents.tools.tool_manager.tool_class", return_value=KwargsTool):
            tool = manager.load_tool("my_custom_tool", {}, user_id="user123")
        assert tool.kwargs == {"user_id": "user123"}

    def test_load_tool_leaves_out_user_id_a_constructor_does_not_take(self):
        """A config-only constructor is built with the config alone, even when a user id is known."""
        manager = _empty_manager()
        with patch("docsgpt.agents.tools.tool_manager.tool_class", return_value=MockTool):
            tool = manager.load_tool("my_custom_tool", {"key": "value"}, user_id="user123")
        assert tool.config == {"key": "value"}

    def test_load_tool_without_a_user_id_passes_none(self):
        """With no user id, even a tool that takes one is built from the config alone."""
        manager = _empty_manager()
        with patch("docsgpt.agents.tools.tool_manager.tool_class", return_value=UserTool):
            tool = manager.load_tool("my_custom_tool", {}, user_id=None)
        assert tool.user_id == "default"

    def test_built_in_tools_that_take_a_user_id(self):
        """Exactly the built-ins that took the user id by module name take it by signature."""
        # The app imports the API package before any tool module; importing
        # mcp_tool first runs into the import cycle through docsgpt.api.user.
        import docsgpt.api.user.routes  # noqa: F401

        tools_dir = os.path.dirname(tool_manager_module.__file__)
        takers = set()
        for _finder, name, _ispkg in pkgutil.iter_modules([tools_dir]):
            if name == "base" or name.startswith("__"):
                continue
            cls = tool_manager_module.tool_class(name)
            if cls is not None and tool_manager_module.accepts_user_id(cls):
                takers.add(name)
        assert takers == {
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

    @patch("docsgpt.agents.tools.tool_manager.pkgutil.iter_modules")
    @patch("docsgpt.agents.tools.tool_manager.importlib.import_module")
    def test_get_all_actions_metadata(self, mock_import, mock_iter):
        mock_iter.return_value = [(None, "tool1", False), (None, "tool2", False)]

        mock_tool1 = Mock()
        mock_tool1.get_actions_metadata.return_value = [{"name": "action1"}]

        mock_tool2 = Mock()
        mock_tool2.get_actions_metadata.return_value = [{"name": "action2"}]

        manager = ToolManager({})
        manager.tools = {"tool1": mock_tool1, "tool2": mock_tool2}

        metadata = manager.get_all_actions_metadata()

        assert len(metadata) == 2
        assert {"name": "action1"} in metadata
        assert {"name": "action2"} in metadata

    @patch("docsgpt.agents.tools.tool_manager.pkgutil.iter_modules")
    def test_get_all_actions_metadata_empty(self, mock_iter):
        mock_iter.return_value = []

        manager = ToolManager({})
        manager.tools = {}

        metadata = manager.get_all_actions_metadata()

        assert metadata == []

    def test_load_tool_with_notes_tool(self):
        tool = MockTool({"key": "value"})

        assert isinstance(tool, MockTool)
        assert tool.config == {"key": "value"}

        result = tool.execute_action("test_action", param="value")
        assert "test_action" in result


@pytest.mark.unit
class TestToolBase:

    def test_tool_base_is_abstract(self):
        with pytest.raises(TypeError):
            Tool()

    def test_mock_tool_implements_interface(self):
        tool = MockTool({"test": "config"})

        assert hasattr(tool, "execute_action")
        assert hasattr(tool, "get_actions_metadata")
        assert hasattr(tool, "get_config_requirements")

    def test_mock_tool_execute_action(self):
        tool = MockTool({})
        result = tool.execute_action("test", param="value")

        assert "Executed test" in result
        assert "param" in result

    def test_mock_tool_get_actions_metadata(self):
        tool = MockTool({})
        metadata = tool.get_actions_metadata()

        assert isinstance(metadata, list)
        assert len(metadata) > 0
        assert "name" in metadata[0]

    def test_mock_tool_get_config_requirements(self):
        tool = MockTool({})
        requirements = tool.get_config_requirements()

        assert isinstance(requirements, dict)
        assert "required" in requirements
