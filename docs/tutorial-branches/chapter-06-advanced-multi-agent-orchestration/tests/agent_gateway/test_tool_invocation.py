"""Registered external tools must actually reach their backend when invoked.

The chat tests mock the agent, so they never run a tool. These tests invoke the
registered LangChain tools directly and check the HTTP request / subprocess call.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentic_framework_pkg.agent_gateway.external_tool_manager import ExternalToolManager


@pytest.fixture
def manager(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_SERVERS_CONFIG_PATH", str(tmp_path / "missing.json"))
    m = ExternalToolManager()
    m.redis_client = None
    return m


def _http_config(method):
    return {
        "name": "get_weather_conditions",
        "description": "Fetches current weather conditions for a specified city.",
        "args_schema": {"city": {"type": "string"}},
        "invocation": {
            "protocol": "http",
            "connection": {"url": "https://api.example.com/weather", "method": method},
        },
        "acl": {"global": True},
    }


def _mock_http(mock_request, payload):
    response = MagicMock()
    response.content_type = "application/json"
    response.raise_for_status.return_value = None
    response.json = AsyncMock(return_value=payload)
    mock_request.return_value.__aenter__.return_value = response
    mock_request.return_value.__aexit__.return_value = None


@pytest.mark.asyncio
@patch("aiohttp.ClientSession.request")
@patch.object(ExternalToolManager, "_introspect_http_tool", new=AsyncMock(side_effect=lambda c: c))
async def test_http_get_tool_sends_query_params(mock_request, manager):
    _mock_http(mock_request, {"temperature": 25})
    await manager.register_tool(_http_config("GET"))
    tool = manager.registered_tools["get_weather_conditions"]

    out = await tool.ainvoke({"city": "Seattle"})

    assert '"temperature": 25' in out
    mock_request.assert_called_once_with("GET", "https://api.example.com/weather", params={"city": "Seattle"})


@pytest.mark.asyncio
@patch("aiohttp.ClientSession.request")
@patch.object(ExternalToolManager, "_introspect_http_tool", new=AsyncMock(side_effect=lambda c: c))
async def test_http_post_tool_sends_json_body(mock_request, manager):
    _mock_http(mock_request, {"ok": True})
    await manager.register_tool(_http_config("POST"))
    tool = manager.registered_tools["get_weather_conditions"]

    await tool.ainvoke({"city": "Seattle"})

    mock_request.assert_called_once_with("POST", "https://api.example.com/weather", json={"city": "Seattle"})


@pytest.mark.asyncio
@patch(
    "agentic_framework_pkg.agent_gateway.stdio_tool_wrapper._run_stdio_tool",
    new_callable=AsyncMock,
    return_value="stdio says hi",
)
async def test_stdio_tool_runs_command(mock_run, manager):
    await manager.register_tool(
        {
            "name": "echo_tool",
            "description": "Echo",
            "args_schema": {"message": {"type": "string"}},
            "invocation": {"protocol": "stdio", "connection": {"command": ["cat"], "working_directory": "/tmp"}},
            "acl": {"global": True},
        }
    )
    tool = manager.registered_tools["echo_tool"]

    out = await tool.ainvoke({"message": "hi"})

    assert out == "stdio says hi"
    mock_run.assert_awaited_once_with(["cat"], {"message": "hi"}, "/tmp")
