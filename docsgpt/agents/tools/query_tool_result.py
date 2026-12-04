"""Server-side tool that reads a tool result too large for the context, stored by ref."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from docsgpt.agents.tools.action_contracts import arr, contract, obj, scalar, with_contracts
from docsgpt.agents.tools.base import Tool

QUERY_TOOL_RESULT_TOOL_ID = "query_tool_result"
QUERY_TOOL_RESULT = "query_tool_result"


def query_tool_name_free(tools_dict: Dict[str, Any]) -> bool:
    """Whether no tool but this one has an action named ``query_tool_result``."""
    for key, tool in tools_dict.items():
        if key == QUERY_TOOL_RESULT_TOOL_ID or not isinstance(tool, dict):
            continue
        names = [a.get("name") for a in tool.get("actions") or [] if isinstance(a, dict)]
        if tool.get("name") == "api_tool":
            names.extend((tool.get("config") or {}).get("actions") or {})
        if QUERY_TOOL_RESULT in names:
            return False
    return True


def add_query_tool_result_tool(tools_dict: Dict[str, Any]) -> bool:
    """Add the tool to ``tools_dict`` unless another tool already uses its name; whether it is there now."""
    if QUERY_TOOL_RESULT_TOOL_ID in tools_dict:
        return True
    if not query_tool_name_free(tools_dict):
        return False
    actions = [{**meta, "active": True} for meta in QueryToolResultTool().get_actions_metadata()]
    tools_dict[QUERY_TOOL_RESULT_TOOL_ID] = {
        "id": QUERY_TOOL_RESULT_TOOL_ID,
        "name": QUERY_TOOL_RESULT,
        "actions": actions,
        "config": {},
    }
    return True


class QueryToolResultTool(Tool):
    """Query Tool Result

    Reads part of a stored tool result: a JMESPath expression over JSON, or
    pages and a line filter over text.
    """

    internal = True
    action_contracts = {
        QUERY_TOOL_RESULT: contract(
            {
                "anyOf": [
                    obj(
                        {
                            "ref": scalar("string"),
                            "expression": scalar("string"),
                            "pattern": scalar("string"),
                            "total": scalar("integer", "Items in the selected list."),
                            "offset": scalar("integer"),
                            "count": scalar("integer", "Items on this page."),
                            "items": arr({}, "This page of the selected list."),
                            "next_offset": scalar("integer", "Where the next page starts; absent on the last."),
                            "result": {"description": "The selected value, when it is not a list."},
                            "truncated_result": scalar("string"),
                            "truncated_item": scalar("string"),
                            "note": scalar("string"),
                            "pattern_note": scalar("string"),
                        },
                        required=["ref"],
                        description="A JSON result: a page of the selected list, or the selected value.",
                    ),
                    scalar("string", "A text result's lines under a header, or an error that shows the shape."),
                ]
            },
            read_only=True,
        ),
    }

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}

    def get_actions_metadata(self) -> List[Dict[str, Any]]:
        actions = [
            {
                "name": QUERY_TOOL_RESULT,
                "description": (
                    "Read a tool result that was too large for the context and was stored as a ref "
                    "(res-...). For a JSON result pass a JMESPath expression to count, filter, sort, "
                    "project or slice it (e.g. length(@), [?status=='open'].id, sort_by(@, &price)[-5:]); "
                    "offset and limit page through a list. For a text result offset and limit page "
                    "through its lines and pattern keeps only matching lines."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "ref": {
                            "type": "string",
                            "description": "The stored result's ref, like res-20260101-a1b2c3d4e5f6.",
                        },
                        "expression": {
                            "type": "string",
                            "description": "JMESPath expression over a JSON result; the whole result when omitted.",
                        },
                        "pattern": {
                            "type": "string",
                            "description": (
                                "Regular expression (case-insensitive) keeping only matching lines or list items."
                            ),
                        },
                        "offset": {"type": "integer", "description": "Items or lines to skip; 0 by default."},
                        "limit": {"type": "integer", "description": "Most items or lines to return."},
                    },
                    "required": ["ref"],
                    "additionalProperties": False,
                },
            }
        ]
        return with_contracts(actions, self.action_contracts)

    def get_config_requirements(self) -> Dict[str, Any]:
        return {}

    def execute_action(self, action_name: str, **kwargs: Any) -> Any:
        from docsgpt.agents.tool_result_refs import load_result, query_stored

        if action_name != QUERY_TOOL_RESULT:
            return f"Error: unknown action '{action_name}'."
        ref = str(kwargs.get("ref") or "").strip()
        if not ref:
            return "Error: ref is required."
        stored = load_result(ref, executor=self.config.get("executor"))
        if stored is None:
            return (
                f"Error: no stored result {ref} here. It may belong to another participant's turn in a shared "
                "conversation, or it may have expired; call the tool that produced it again."
            )
        return query_stored(
            stored,
            expression=kwargs.get("expression"),
            pattern=kwargs.get("pattern"),
            offset=kwargs.get("offset"),
            limit=kwargs.get("limit"),
        )
