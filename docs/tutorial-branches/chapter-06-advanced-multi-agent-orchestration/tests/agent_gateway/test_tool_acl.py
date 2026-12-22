"""Access control for externally registered tools must hold with or without Redis."""

import pytest

from agentic_framework_pkg.agent_gateway.external_tool_manager import ExternalToolManager


def _tool(name, acl):
    return {
        "name": name,
        "description": f"{name} tool",
        "args_schema": {},
        "invocation": {"protocol": "stdio", "connection": {"command": ["echo", "hi"]}},
        "acl": acl,
    }


@pytest.fixture
def manager(monkeypatch, tmp_path):
    # No file-based tools and no Redis.
    monkeypatch.setenv("MCP_SERVERS_CONFIG_PATH", str(tmp_path / "missing.json"))
    m = ExternalToolManager()
    m.redis_client = None
    return m


@pytest.mark.asyncio
async def test_acl_is_enforced_without_redis(manager):
    await manager.register_tool(_tool("public", {"global": True}))
    await manager.register_tool(_tool("admins_only", {"global": False, "groups": ["admins"]}))
    await manager.register_tool(_tool("alice_only", {"users": ["alice"]}))
    await manager.register_tool(_tool("no_acl", {}))

    def names(tools):
        return sorted(t.name for t in tools)

    assert names(await manager.get_authorized_tools("mallory", [])) == ["public"]
    assert names(await manager.get_authorized_tools("bob", ["admins"])) == ["admins_only", "public"]
    assert names(await manager.get_authorized_tools("alice", [])) == ["alice_only", "public"]
    assert names(await manager.get_authorized_tools(None, [])) == ["public"]


@pytest.mark.asyncio
async def test_unreachable_redis_is_treated_as_no_redis(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_SERVERS_CONFIG_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")  # nothing listens on port 1
    m = ExternalToolManager()
    await m.connect_redis()
    assert m.redis_client is None
    await m.register_tool(_tool("secret", {"groups": ["admins"]}))
    assert await m.get_authorized_tools("mallory", []) == []
