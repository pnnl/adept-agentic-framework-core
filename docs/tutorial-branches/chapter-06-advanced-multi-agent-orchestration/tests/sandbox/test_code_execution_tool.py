"""Routing tests for the execute_code MCP tool.

These go through the registered ``execute_code`` tool, so they check which backend a
request actually reaches. The backends themselves are mocked; real nsjail runs are
covered in test_nsjail_runner.py.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

import agentic_framework_pkg.sandbox_mcp_server.tools.code_execution_tool as cet

OK_RESULT = {"stdout": "42\n", "stderr": "", "exit_code": 0, "plots": []}


class _CapturingMCP:
    """Minimal stand-in for FastMCP that captures the decorated tool function."""

    def __init__(self):
        self.tools = {}

    def tool(self, *args, **kwargs):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture
def execute_code():
    mcp = _CapturingMCP()
    cet.register_tools(mcp)
    return mcp.tools["execute_code"]


@pytest.fixture
def ctx():
    c = MagicMock()
    c.info = AsyncMock()
    c.warning = AsyncMock()
    c.error = AsyncMock()
    return c


@pytest.fixture
def backends(monkeypatch):
    """Mock both backends and report which one was called."""
    nsjail_run = MagicMock(return_value=OK_RESULT)
    docker_run = MagicMock(return_value=OK_RESULT)
    monkeypatch.setattr(cet.nsjail_runner, "run_in_nsjail", nsjail_run)
    monkeypatch.setattr(cet.nsjail_runner, "is_available", lambda: True)
    monkeypatch.setattr(cet, "_run_code_in_sandbox_sync", docker_run)
    monkeypatch.setattr(cet, "LLM_SANDBOX_AVAILABLE", True)
    return {"nsjail": nsjail_run, "docker": docker_run}


@pytest.mark.asyncio
async def test_nsjail_backend_runs_plain_code_in_nsjail(execute_code, ctx, backends, monkeypatch):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "nsjail")
    result = await execute_code(ctx, code="print(42)", language="python")
    assert result["status"] == "success"
    backends["nsjail"].assert_called_once_with("print(42)", "python", cet.EXEC_TIMEOUT_SECONDS)
    backends["docker"].assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["javascript", "shell"])
async def test_nsjail_backend_runs_other_languages_in_nsjail(execute_code, ctx, backends, monkeypatch, language):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "nsjail")
    await execute_code(ctx, code="x", language=language)
    backends["nsjail"].assert_called_once()
    backends["docker"].assert_not_called()


@pytest.mark.asyncio
async def test_nsjail_backend_plot_capture_uses_docker(execute_code, ctx, backends, monkeypatch):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "nsjail")
    await execute_code(ctx, code="plot()", language="python", generate_plot=True)
    backends["docker"].assert_called_once()
    backends["nsjail"].assert_not_called()


@pytest.mark.asyncio
async def test_nsjail_backend_custom_image_uses_docker(execute_code, ctx, backends, monkeypatch):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "nsjail")
    await execute_code(ctx, code="print(1)", language="python", sandbox_image="my/image:1")
    backends["docker"].assert_called_once()
    backends["nsjail"].assert_not_called()


@pytest.mark.asyncio
async def test_nsjail_backend_fails_closed_without_binary(execute_code, ctx, backends, monkeypatch):
    """A missing nsjail binary must be an error, not a silent downgrade to Docker."""
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "nsjail")
    monkeypatch.setattr(cet.nsjail_runner, "is_available", lambda: False)
    result = await execute_code(ctx, code="print(42)", language="python")
    assert result["status"] == "error"
    assert "nsjail" in result["message"]
    backends["nsjail"].assert_not_called()
    backends["docker"].assert_not_called()


@pytest.mark.asyncio
async def test_nsjail_backend_rejects_unsupported_language(execute_code, ctx, backends, monkeypatch):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "nsjail")
    result = await execute_code(ctx, code="puts 1", language="ruby")
    assert result["status"] == "error"
    backends["nsjail"].assert_not_called()
    backends["docker"].assert_not_called()


@pytest.mark.asyncio
async def test_docker_backend_never_uses_nsjail(execute_code, ctx, backends, monkeypatch):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "docker")
    result = await execute_code(ctx, code="print(42)", language="python")
    assert result["status"] == "success"
    backends["docker"].assert_called_once()
    backends["nsjail"].assert_not_called()


@pytest.mark.asyncio
async def test_unknown_backend_is_reported_as_misconfigured(execute_code, ctx, backends, monkeypatch):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "bogus")
    result = await execute_code(ctx, code="print(42)", language="python")
    assert result["status"] == "error"
    assert "misconfigured" in result["message"]
    backends["nsjail"].assert_not_called()
    backends["docker"].assert_not_called()


@pytest.mark.asyncio
async def test_nonzero_exit_is_reported_as_error(execute_code, ctx, backends, monkeypatch):
    monkeypatch.setattr(cet, "SANDBOX_BACKEND", "nsjail")
    backends["nsjail"].return_value = {"stdout": "", "stderr": "boom", "exit_code": 1, "plots": []}
    result = await execute_code(ctx, code="raise SystemExit(1)", language="python")
    assert result["status"] == "error"
    assert result["exit_code"] == 1
    assert result["stderr"] == "boom"


def test_docker_sandbox_session_has_no_network_and_limits(monkeypatch):
    """The llm-sandbox path (plots, custom images, docker backend) gets no network and limits."""
    captured = {}

    class FakeSession:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            result = MagicMock(stdout="ok", stderr="", exit_code=0, plots=[])
            session = MagicMock()
            session.run.return_value = result
            return session

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cet, "LLM_SANDBOX_AVAILABLE", True)
    monkeypatch.setattr(cet, "ArtifactSandboxSession", FakeSession)
    cet._run_code_in_sandbox_sync("print(1)", "python", generate_plot=True)

    rc = captured["runtime_configs"]
    assert rc["network_mode"] == "none"
    assert rc["mem_limit"] and rc["memswap_limit"] == rc["mem_limit"]
    assert rc["pids_limit"] > 0
    assert captured["enable_plotting"] is True
