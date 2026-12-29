"""Initial action permissions for the Bitpont MCP preset."""

import pytest

from docsgpt.connectors import catalog, permissions


@pytest.mark.parametrize("catalogue", ["compact", "legacy_standard", "standard"])
def test_bitpont_enables_only_discovery_reads(catalogue: str) -> None:
    """Keep the dispatcher and direct actions off even if the server advertises more tools."""
    preset = catalog.get_definition("mcp:bitpont")
    assert preset is not None
    assert catalog.preset_url(preset, {}) == "https://www.bitpont.com/api/v1/mcp?catalog=compact"
    assert preset.auth_kind == "mcp"

    read_only = {
        "bitpont_searchTools": True,
        "bitpont_getTool": True,
        "bitpont_callTool": False,
    }
    if catalogue == "legacy_standard":
        read_only.update({
            "bitpont_networks": True,
            "bitpont_earnOfferingSearch": True,
            "bitpont_checkInputs": True,
            "bitpont_swapQuote": False,
            "bitpont_bridgeQuote": False,
            "bitpont_executionPreflight": True,
            "bitpont_executionLookup": True,
        })
    elif catalogue == "standard":
        # The 15-tool listing has different discovery names. If a server
        # ignores the compact query, nothing on this list may start enabled.
        read_only = {
            "bitpont_discoverTools": True,
            "bitpont_getToolSchema": True,
            "bitpont_getToolSchemas": True,
            "bitpont_listCapabilities": True,
            "bitpont_resolveIntent": True,
            "bitpont_getWorkflow": True,
            "bitpont_validateArguments": True,
            "bitpont_callTool": False,
            "bitpont_simulateTool": True,
            "bitpont_getToolPermissions": True,
            "bitpont_getToolExamples": True,
            "bitpont_getToolStatus": True,
            "bitpont_compareSwapRoutes": True,
            "bitpont_checkPlan": True,
            "bitpont_resumeExecution": True,
        }
    actions = [
        {"name": name, "annotations": {"readOnlyHint": hint}}
        for name, hint in read_only.items()
    ]

    stamped = permissions.apply_default_permissions("mcp_tool", actions, enabled=preset.default_actions)
    assert set(preset.default_actions) == {"bitpont_searchTools", "bitpont_getTool"}
    assert {action["name"] for action in stamped} == set(read_only)
    expected = set() if catalogue == "standard" else set(preset.default_actions)
    for action in stamped:
        if action["name"] in expected:
            assert action["access"] == "read"
            assert permissions.action_permission(action) == "always"
        else:
            assert permissions.action_permission(action) == "off", action["name"]
