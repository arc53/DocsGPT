"""Server-side tool that runs a model-written Python script over the turn's read-only tool actions."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from docsgpt.agents.tool_scripts import RUN_TOOL_SCRIPT, run, run_tool_script_action
from docsgpt.agents.tools.action_contracts import contract
from docsgpt.agents.tools.base import Tool


class RunToolScriptTool(Tool):
    """Run Tool Script

    Runs a Python script in the Monty sandbox whose functions are the turn's
    read-only tool actions; only the script's final value comes back.
    """

    internal = True
    action_contracts = {
        RUN_TOOL_SCRIPT: contract(
            {
                "description": (
                    "The script's final value (JSON), what it printed, both as {result, printed}, or an error "
                    "with its traceback and the tool calls it made."
                )
            },
            # Its calls only read; scripts still never call it (``tool_scripts.EXCLUDED_TOOLS``).
            read_only=True,
        ),
    }

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}

    def get_actions_metadata(self) -> List[Dict[str, Any]]:
        return [run_tool_script_action()]

    def get_config_requirements(self) -> Dict[str, Any]:
        return {}

    def execute_action(self, action_name: str, **kwargs: Any) -> Any:
        if action_name != RUN_TOOL_SCRIPT:
            return f"Error: unknown action '{action_name}'."
        executor = self.config.get("executor")
        if executor is None:
            return "Error: tool scripts can't run here."
        return run(executor, kwargs.get("code"))
